"""Bounded, advisory geometry extraction for the existing Airport Maps job."""
from collections import Counter
from ctypes import byref, c_float, c_int, c_uint
from functools import lru_cache
from hashlib import sha256
import io
import math
import re

from PIL import Image, ImageOps

from airport_maps import bounds_of, coordinate, encoded, physical_width, points, project, ring_ok, unproject


MAX_DOCUMENT = 10 * 1024**2
MAX_IMAGE_PIXELS = 36_000_000
MAX_PAGES = 50
MAX_CANDIDATES = 180
KINDS = ('runway', 'taxiway', 'apron', 'terminal', 'building', 'hangar')
RUNWAY_END = re.compile(r'(?:0[1-9]|[12][0-9]|3[0-6])[LRC]?')


def read_diagram(raw, format, page):
    """Return a sanitized preview and any safely separable vector outlines."""
    if len(raw) > MAX_DOCUMENT or type(page) is not int or not 1 <= page <= MAX_PAGES:
        raise ValueError('Airport diagram or page exceeds the analysis limit')
    if format == 'pdf':
        import pypdfium2 as pdfium
        with pdfium.PdfDocument(raw) as document:
            page_count = len(document)
            if page_count > MAX_PAGES or page > page_count:
                raise ValueError(f'Select a page between 1 and {min(page_count, MAX_PAGES)}')
            sheet = document[page - 1]
            try:
                width, height = sheet.get_size()
                if not 1 <= min(width, height) <= max(width, height) <= 10000:
                    raise ValueError('Unsupported PDF page size')
                bitmap = sheet.render(scale=1800 / max(width, height), draw_annots=False)
                try:
                    image = bitmap.to_pil().convert('RGB')
                finally:
                    bitmap.close()
                vectors = vector_outlines(sheet, image.size, pdfium.raw)
            finally:
                sheet.close()
    else:
        with Image.open(io.BytesIO(raw)) as source:
            if (format not in ('png', 'jpeg') or source.format != format.upper()
                    or source.width * source.height > MAX_IMAGE_PIXELS or page != 1
                    or getattr(source, 'n_frames', 1) != 1):
                raise ValueError('Select a single PNG or JPEG of at most 36 megapixels')
            source.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
            rgba = ImageOps.exif_transpose(source).convert('RGBA')
            image = Image.new('RGB', rgba.size, 'white')
            image.paste(rgba, mask=rgba.getchannel('A'))
        page_count, vectors = 1, []
    if min(image.size) < 160:
        raise ValueError('Diagram is too small for geometry comparison')
    return image, page_count, vectors


def vector_outlines(sheet, size, pdf):
    # Mixed paths, curved subpaths and form objects are handled by raster analysis.
    # Text objects, unfilled strokes, frames and tiny symbols are excluded here.
    if sheet.get_rotation():
        return []
    left, bottom, right, top = sheet.get_bbox()
    vectors = []
    for index, obj in enumerate(sheet.get_objects(filter=[pdf.FPDF_PAGEOBJ_PATH], max_depth=1)):
        if index >= 6000:
            break
        count = pdf.FPDFPath_CountSegments(obj.raw)
        mode, stroke = c_int(), c_int()
        if not 4 <= count <= 200 or not pdf.FPDFPath_GetDrawMode(obj.raw, byref(mode), byref(stroke)) or not mode.value:
            continue
        red, green, blue, alpha = (c_uint() for _ in range(4))
        if not pdf.FPDFPageObj_GetFillColor(obj.raw, byref(red), byref(green), byref(blue), byref(alpha)) or alpha.value < 220:
            continue
        color = [red.value, green.value, blue.value]
        if max(color)-min(color) > 20 or max(color) > 240:
            continue
        matrix = obj.get_matrix()
        outline = []
        for i in range(count):
            segment = pdf.FPDFPath_GetPathSegment(obj.raw, i)
            x, y = c_float(), c_float()
            if (pdf.FPDFPathSegment_GetType(segment) != (pdf.FPDF_SEGMENT_MOVETO if i == 0 else pdf.FPDF_SEGMENT_LINETO)
                    or not pdf.FPDFPathSegment_GetPoint(segment, byref(x), byref(y))):
                break
            a, b = matrix.on_point(x.value, y.value)
            outline.append(((a-left)*size[0]/(right-left), (top-b)*size[1]/(top-bottom)))
        if len(outline) == count and (pdf.FPDFPathSegment_GetClose(segment) or math.dist(outline[0], outline[-1]) < 1):
            vectors.append((round(sum(color)/3), outline))
    return vectors


def runway_lines(dark, width):
    import cv2
    import numpy as np
    # Eliminate fine chart grids and text strokes before finding long pavement axes.
    thickness = max(3, round(width*.003) | 1)
    core = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((thickness, thickness), np.uint8))
    minimum = max(35, round(width*.12))
    lines = cv2.HoughLinesP(core, 1, np.pi/720, max(24, minimum//2), minLineLength=minimum, maxLineGap=max(4, round(width*.012)))
    merged = []
    for a, b, c, d in sorted((row[0].tolist() for row in lines) if lines is not None else [],
                              key=lambda line: (-math.dist(line[:2], line[2:]), line))[:800]:
        start, end = np.array((a,b), float), np.array((c,d), float)
        length = np.linalg.norm(end-start)
        axis = (end-start)/length
        for group in merged:
            origin, direction, low, high = group
            offset = np.array([-direction[1], direction[0]])
            bounds = sorted([np.dot(start-origin,direction), np.dot(end-origin,direction)])
            if (abs(np.dot(axis,direction)) > .998 and max(abs(np.dot(start-origin,offset)),abs(np.dot(end-origin,offset))) < width*.009
                    and bounds[0] <= high+width*.008 and bounds[1] >= low-width*.008):
                group[2:] = [min(low,bounds[0]),max(high,bounds[1])]
                break
        else:
            if len(merged)<40:
                merged.append([start,axis,0,length])
    return [(list(origin+axis*low), list(origin+axis*high)) for origin,axis,low,high in merged]


def structural_shapes(image, vectors):
    import cv2
    import numpy as np
    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    height, width = gray.shape
    # Grayscale airport diagrams commonly use solid dark buildings and gray pavement.
    dark = cv2.inRange(gray, 0, 82)
    pavement = cv2.inRange(gray, 145, 228)
    if vectors:
        for tone, outline in vectors:
            contour=np.round(outline).astype(np.int32)
            if cv2.contourArea(contour) > width*height*.000035:
                if tone <= 82:cv2.fillPoly(dark,[contour],255)
                elif 145 <= tone <= 228:cv2.fillPoly(pavement,[contour],255)
    axes = runway_lines(dark, width)
    for start,end in axes:
        cv2.line(dark,tuple(round(x) for x in start),tuple(round(x) for x in end),0,max(5,round(width*.018)))
    kernel=lambda fraction:cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(max(3,round(width*fraction)|1),)*2)
    buildings=cv2.morphologyEx(dark,cv2.MORPH_OPEN,kernel(.0035))
    aprons=cv2.morphologyEx(pavement,cv2.MORPH_OPEN,kernel(.015))
    taxiways=cv2.morphologyEx(cv2.subtract(pavement,aprons),cv2.MORPH_OPEN,kernel(.002))
    result=[('runway','LineString',[a,b]) for a,b in axes]
    for kind,mask,minimum in [('building',buildings,.000045),('apron',aprons,.00018),('taxiway',taxiways,.000048)]:
        contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        for contour in sorted(contours,key=cv2.contourArea,reverse=True)[:70]:
            area=cv2.contourArea(contour)
            x,y,w,h=cv2.boundingRect(contour)
            if not width*height*minimum<=area<=width*height*.11 or x<=1 or y<=1 or x+w>=width-1 or y+h>=height-1:
                continue
            if kind=='building' and (max(w,h)>7*min(w,h) or area<.33*w*h):
                continue
            outline=cv2.approxPolyDP(contour, max(.9,width*.0008), True)[:,0,:].tolist()
            if 3<=len(outline)<=220:
                result.append((kind,'Polygon',outline+[outline[0]]))
    return result[:MAX_CANDIDATES]


def similarity(source,target):
    # Uniform scale, rotation and translation only. The page Y axis is flipped.
    src=[complex(x,-y) for x,y in source];dst=[complex(x,y) for x,y in target]
    center=sum(src)/len(src);origin=sum(dst)/len(dst)
    denominator=sum(abs(p-center)**2 for p in src)
    if denominator<16:
        raise ValueError('Control points are too close together')
    scale=sum((q-origin)*(p-center).conjugate() for p,q in zip(src,dst))/denominator
    return scale,origin-scale*center


def mapped(transform, point):
    value=transform[0]*complex(point[0],-point[1])+transform[1]
    return value.real,value.imag


def runway_controls(geo):
    groups={}
    for feature in geo['features']:
        if feature['properties']['feature']=='runway' and feature['geometry']['type']=='LineString':
            key=feature['properties'].get('ref') or feature['id']
            coords=feature['geometry']['coordinates']
            groups.setdefault(key,[]).extend([project(*coords[0]),project(*coords[-1])])
    return [(key,max(((a,b) for a in nodes for b in nodes),key=lambda ends:math.dist(*ends))) for key,nodes in sorted(groups.items())[:24]]


def normalize_runway_glyph(mask):
    import cv2
    return cv2.resize(mask, (24, 32), interpolation=cv2.INTER_AREA).astype('float32') / 255


@lru_cache(maxsize=1)
def runway_glyph_templates():
    import cv2
    import numpy as np
    from PIL import ImageDraw, ImageFont

    templates = {}
    font = ImageFont.load_default(size=48)
    for char in '0123456789LRC':
        samples = []
        for face in (cv2.FONT_HERSHEY_SIMPLEX, cv2.FONT_HERSHEY_DUPLEX):
            for stroke in (2, 4, 6):
                canvas = np.zeros((64, 64), dtype='uint8')
                cv2.putText(canvas, char, (4, 54), face, 1.65, 255, stroke, cv2.LINE_AA)
                samples.append(canvas)
        for stroke in (0, 1, 2):
            canvas = Image.new('L', (64, 64))
            ImageDraw.Draw(canvas).text((4, 0), char, font=font, fill=255, stroke_width=stroke)
            samples.append(np.asarray(canvas))
        templates[char] = []
        for sample in samples:
            x, y, w, h = cv2.boundingRect(sample)
            templates[char].append((normalize_runway_glyph(sample[y:y+h, x:x+w]), w/h))
    return templates


def runway_end_labels(mask, axes):
    """Read short, horizontal runway designators next to the ends of dark runway strokes."""
    import cv2
    import numpy as np

    _, components, stats, centers = cv2.connectedComponentsWithStats(mask)
    height, width = mask.shape
    resolution = max(width, height)
    glyphs = []
    templates = runway_glyph_templates()
    for index, ((left, top, w, h, area), (x, y)) in enumerate(zip(stats[1:], centers[1:]), 1):
        if not .005*resolution <= h <= .027*resolution or not .19*h <= w <= 1.15*h or area < .22*w*h:
            continue
        if not any(math.dist(end, (x, y)) < .06*resolution for axis in axes for end in axis):
            continue
        shape = normalize_runway_glyph((components[top:top+h,left:left+w] == index).astype('uint8')*255)
        costs = sorted((min(float(np.mean(np.abs(shape-ref)))+.18*abs(w/h-aspect)
                            for ref,aspect in source),char) for char,source in templates.items())
        letters = {char:score for score,char in costs if score <= .26 and score <= costs[0][0]+.045}
        if letters:
            glyphs.append((x,y,left,w,h,letters))
    return glyphs


def runway_label_score(glyphs, end, opposite, name):
    vector = ((end[0]-opposite[0]),(end[1]-opposite[1]))
    length = math.hypot(*vector)
    if length <= 0:
        return None
    ux, uy = (v/length for v in vector)
    nearby = []
    for glyph in glyphs:
        x,y,_,_,h,_ = glyph
        dx,dy=x-end[0],y-end[1]
        if -1.6*h <= dx*ux+dy*uy <= 5.5*h and abs(dx*uy-dy*ux)<=4.8*h:
            nearby.append(glyph)
    best = None
    for first in nearby:
        if name[0] not in first[-1]:
            continue
        groups = [(first[-1][name[0]], first)]
        for char in name[1:]:
            groups = [(cost+g[-1][char],g) for cost,previous in groups for g in nearby
                      if char in g[-1] and -.10*previous[4]<=g[2]-previous[2]-previous[3]<=.55*previous[4]
                      and abs(g[1]-previous[1])<=.24*previous[4]
                      and .78<=g[4]/previous[4]<=1.24]
        for cost,last in groups:
            center=((first[0]+last[0])/2,(first[1]+last[1])/2)
            dx,dy=center[0]-end[0],center[1]-end[1]
            if not (-1.15*first[4] <= dx*ux+dy*uy <= 4.7*first[4]
                    and abs(dx*uy-dy*ux)<=3.9*first[4]):
                continue
            score=cost/len(name)+.012*math.dist(center,end)/first[4]
            if best is None or score<best:
                best=score
    return best


def measure_runway_stroke(mask, axis):
    """Estimate the centerline and width from multiple mid-runway cross sections."""
    import numpy as np

    start,end = np.asarray(axis,dtype=float)
    direction = end-start
    length = np.linalg.norm(direction)
    perpendicular = np.array([-direction[1],direction[0]])/length
    limit = round(max(mask.shape)*.04)
    offsets = np.arange(-limit,limit+1)
    widths,centers = [],[]
    for position in np.linspace(.14,.86,19):
        line = np.rint(start+position*direction+offsets[:,None]*perpendicular).astype(int)
        x,y = line.T
        inside = (x>=0)&(x<mask.shape[1])&(y>=0)&(y<mask.shape[0])
        ink = np.zeros(len(offsets),dtype=bool)
        ink[inside] = mask[y[inside],x[inside]]!=0
        edges = np.flatnonzero(np.diff(np.r_[False,ink,False]))
        tracks = [(lo-limit,hi-limit-1) for lo,hi in zip(edges[::2],edges[1::2])
                  if 4<=hi-lo<=limit and lo-limit<=4 and hi-limit>=-4]
        if tracks:
            lo,hi=min(tracks,key=lambda span:max(0,span[0],-span[1]))
            widths.append(hi-lo+1)
            centers.append((lo+hi)/2)
    if len(widths)<11:
        return axis,None
    width=float(np.median(widths))
    samples=[c for c,w in zip(centers,widths) if .75*width<=w<=1.25*width]
    if len(samples)<9:
        return axis,None
    center=perpendicular*np.median(samples)
    return [(start+center).tolist(),(end+center).tolist()],width


def align_labelled_runways(image, axes, known, widths, ground_factor):
    """Direction is accepted only if both printed ends match their surveyed designations."""
    from itertools import product
    import cv2
    import numpy as np

    mask=cv2.inRange(cv2.cvtColor(np.asarray(image),cv2.COLOR_RGB2GRAY),0,114)
    glyphs = runway_end_labels(mask, axes)
    centered = [measure_runway_stroke(mask,axis) for axis in axes]
    alternatives = []
    for name,target in known:
        names = name.split('/')
        if len(names)!=2 or any(not RUNWAY_END.fullmatch(end) for end in names):
            return None
        matches = []
        for index,((centerline,pixel_width),axis) in enumerate(zip(centered,axes)):
            for reverse in (False,True):
                labels = axis[::-1] if reverse else axis
                order = centerline[::-1] if reverse else centerline
                scores = [runway_label_score(glyphs,labels[i],labels[1-i],name) for i,name in enumerate(names)]
                if None in scores:
                    continue
                scale = math.dist(*target)*ground_factor/math.dist(*order)
                if len(known)==1 and name in widths and (pixel_width is None or not .55<=pixel_width*scale/widths[name]<=1.7):
                    continue
                if .1<=scale<=80:
                    matches.append((sum(scores)/2,index,order,target))
        if not matches:
            return None
        if len(known)==1:
            # A fragmented Hough line can end early while still finding the same two labels.
            matches=[row for row in matches if not any(
                math.dist(*other[2])>1.018*math.dist(*row[2]) and other[0]<=row[0]+.025
                and max(math.dist(a,b) for a,b in zip(other[2],row[2]))<.09*math.dist(*other[2])
                for other in matches
            )]
        alternatives.append(sorted(matches,key=lambda match:match[0])[:8])

    solutions = []
    parallel = []
    for combination in product(*alternatives):
        if len({item[1] for item in combination})!=len(known):
            continue
        source = [point for item in combination for point in item[2]]
        target = [point for item in combination for point in item[3]]
        transform = similarity(source,target)
        errors = [math.dist(mapped(transform,p),q)*ground_factor for p,q in zip(source,target)]
        rms = math.sqrt(sum(e*e for e in errors)/len(errors))
        if rms<=45 and max(errors)<=80:
            score = sum(item[0] for item in combination)/len(known)+rms/350
            solutions.append((score,transform,errors,combination,{}))
        elif len(known)==2:
            centerline=align_parallel_centerlines(mask,combination,known,widths,ground_factor)
            if centerline:
                transform,errors,details=centerline
                score=sum(item[0] for item in combination)/2+max(errors)/350
                parallel.append((score,transform,errors,combination,details))
    if not solutions:
        solutions=parallel
    if not solutions:
        return None
    solutions.sort(key=lambda item:item[0])
    score,transform,errors,combination,details = solutions[0]
    corners = ((0,0),(image.width,image.height))
    for other,guess,_,_,_ in solutions[1:]:
        if other>score+.035:
            break
        if max(math.dist(mapped(transform,p),mapped(guess,p))*ground_factor for p in corners)>95:
            return None
    return transform,errors,[dict(candidate=item[1]+1,ref=name) for (name,_),item in zip(known,combination)],details


def align_parallel_centerlines(mask, combination, known, widths, ground_factor):
    """Align two independently labelled parallel runways with unevenly drawn ends."""
    import numpy as np

    def complex_points(points, image=False):
        return np.array([complex(x,-y if image else y) for x,y in points])

    # Survey listings can designate the first end in opposite directions across two strips.
    source=np.array([complex_points(item[2],True) for item in combination])
    surveyed=np.array([complex_points(item[3]) for item in combination])
    source_axis=source[:,1]-source[:,0]; surveyed_axis=surveyed[:,1]-surveyed[:,0]
    directions=surveyed_axis/abs(surveyed_axis)
    if (abs((directions[0]/directions[1]).imag)>.05
            or abs((source_axis[0]/source_axis[1]).imag)/abs(source_axis[0]/source_axis[1])>.05):
        return None
    orientation=np.mean(directions*np.conj(source_axis/abs(source_axis)))
    if abs(orientation)<.99:
        return None
    orientation/=abs(orientation)
    direction=directions[0]
    target_centers=surveyed.mean(axis=1)/direction
    source_centers=(orientation*source).mean(axis=1)/direction
    surveyed_separation=(target_centers[1]-target_centers[0]).imag
    chart_separation=(source_centers[1]-source_centers[0]).imag
    if abs(surveyed_separation)*ground_factor<120 or abs(chart_separation)<25:
        return None
    scale=surveyed_separation/chart_separation
    if not .1<=scale*ground_factor<=80 or not np.all((.89<=scale*abs(source_axis)/abs(surveyed_axis))&
                                                    (scale*abs(source_axis)/abs(surveyed_axis)<=1.11)):
        return None
    offsets=(surveyed-orientation*scale*source)/direction
    translation=complex(np.median(offsets.real),np.mean(offsets.imag))*direction
    transform=orientation*scale,translation
    differences=((transform[0]*source+translation-surveyed)*np.conj(directions[:,None]))*ground_factor
    across=np.abs(differences.imag)
    along=np.abs(differences.real)
    if (across.max()>20 or np.min(np.max(along,axis=1))>45
            or np.any(along>np.minimum(150,.10*abs(surveyed_axis[:,None])*ground_factor))):
        return None
    for (name,_),image_ends,expected in zip(known,source,surveyed):
        directed_axis=[[pattern.real,-pattern.imag] for pattern in image_ends]
        _,stroke=measure_runway_stroke(mask,directed_axis)
        if stroke is None or name in widths and not .55<=stroke*scale*ground_factor/widths[name]<=1.7:
            return None
        sample=(expected[0]+(expected[1]-expected[0])*np.linspace(.15,.85,25)-translation)/transform[0]
        x,y=np.rint(sample.real).astype(int),np.rint(-sample.imag).astype(int)
        valid=(x>=0)&(x<mask.shape[1])&(y>=0)&(y<mask.shape[0])
        if not np.all(valid) or np.mean(mask[y,x]!=0)<.92:
            return None
    return transform,across.ravel().tolist(),dict(metric='centerline',longitudinal_max_m=round(float(along.max()),1))


def outlined_runway_axes(mask):
    """Find long, enclosed white runway interiors, including crossings split by solid ink."""
    import cv2
    import numpy as np

    contours,hierarchy=cv2.findContours(mask,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return []
    minimum=max(mask.shape)*.09
    parts=[]
    for contour,links in zip(contours,hierarchy[0]):
        if links[3]<0:
            continue
        center,(width,length),angle=cv2.minAreaRect(contour)
        if width>length:
            width,length=length,width
        else:
            angle+=90
        if width<3 or length<max(minimum,9*width) or cv2.contourArea(contour)<.82*length*width:
            continue
        angle=math.radians(angle)
        direction=np.array([math.cos(angle),math.sin(angle)])
        center=np.array(center)
        parts.append((center-length/2*direction,center+length/2*direction,width))

    parts.sort(key=lambda part: -np.linalg.norm(part[1]-part[0]))
    parts=parts[:12]
    combined=[]
    for i,(start,end,width) in enumerate(parts):
        direction=(end-start)/np.linalg.norm(end-start)
        normal=np.array([-direction[1],direction[0]])
        for other_start,other_end,other_width in parts[i+1:]:
            if not .85<=other_width/width<=1.18:
                continue
            if max(abs(np.dot(p-start,normal)) for p in (other_start,other_end))>max(2,.14*width):
                continue
            length=np.linalg.norm(end-start)
            lo,hi=sorted(np.dot(p-start,direction) for p in (other_start,other_end))
            if 0<lo-length<=2.5*width or 0<-hi<=2.5*width:
                combined.append((start+min(0,lo)*direction,start+max(length,hi)*direction,width))
    return [([start.tolist(),end.tolist()],float(width)) for start,end,width in combined[:12]+parts]


def align_overlay_geometry(image, axes, features, ground_factor):
    """Match complete runway layouts when a chart only exposes some end designators."""
    from itertools import product
    import cv2
    import numpy as np

    if not 2<=len(features)<=8:
        return None
    mask=cv2.inRange(cv2.cvtColor(np.asarray(image),cv2.COLOR_RGB2GRAY),0,114)
    outlined=outlined_runway_axes(mask)
    if len(axes)+len(outlined)<len(features):
        return None
    centered=[measure_runway_stroke(mask,axis) for axis in axes]+outlined
    axes=axes+[axis for axis,_ in outlined]
    glyphs=runway_end_labels(mask,axes)
    targets=[]
    for feature in features:
        props=feature['properties']
        ends=feature['geometry']['coordinates']
        thresholds=props.get('thresholds',(None,None))
        for points in product(*[(end,threshold) if threshold else (end,) for end,threshold in zip(ends,thresholds)]):
            targets.append((props['ref'],[project(*p) for p in points],props.get('width_m',0)))
    pairs=[]
    for i,(axis,width) in enumerate(centered):
        if width is None:
            continue
        for direction in (0,1):
            detected=axis if not direction else axis[::-1]
            labelled=axes[i] if not direction else axes[i][::-1]
            for j,(ref,coordinates,survey_width) in enumerate(targets):
                scale=math.dist(*coordinates)*ground_factor/math.dist(*detected)
                if not .1<=scale<=80 or survey_width and not .52<=width*scale/survey_width<=1.9:
                    continue
                names=ref.split('/')
                scores=[runway_label_score(glyphs,labelled[index],labelled[1-index],name)
                        for index,name in enumerate(names)]
                contradicted=any(
                    reversed_score is not None and reversed_score<.21 and (score is None or reversed_score+.045<score)
                    for score,reversed_score in zip(scores,[
                        runway_label_score(glyphs,labelled[index],labelled[1-index],names[1-index])
                        for index in range(2)
                    ]))
                if not contradicted:
                    evidence=sum(score is not None and score<=.24 for score in scores)
                    pairs.append((i,j,detected,coordinates,evidence))
    if not pairs:
        return None
    src=np.asarray([p[2] for p in pairs]);geo=np.asarray([p[3] for p in pairs])
    source=src[:,:,0]-1j*src[:,:,1];destination=geo[:,:,0]+1j*geo[:,:,1]
    matches={}
    for anchor in pairs:
        scale,offset=similarity(anchor[2],anchor[3])
        errors=np.abs(scale*source+offset-destination).max(axis=1)*ground_factor
        used_axes,used_runways,chosen=set(),set(),[]
        for k in sorted(np.flatnonzero(errors<=165),key=lambda k:errors[k]-12*pairs[k][4]):
            i,j,_,_,_=pairs[k]
            ref=targets[j][0]
            if i not in used_axes and ref not in used_runways:
                used_axes.add(i);used_runways.add(ref);chosen.append(int(k))
        if len(chosen)==len(features) and sum(pairs[i][4] for i in chosen)>=2:
            matches[tuple(sorted(chosen))]=None
    solutions=[]
    for chosen in matches:
        selected=[pairs[k] for k in chosen]
        xy=[p for _,_,axis,_,_ in selected for p in axis]
        projected=[p for _,_,_,positions,_ in selected for p in positions]
        transform=similarity(xy,projected)
        errors=[math.dist(mapped(transform,p),q)*ground_factor for p,q in zip(xy,projected)]
        rms=math.sqrt(sum(error*error for error in errors)/len(errors))
        if rms<=45 and max(errors)<=80:
            solutions.append((rms-3*sum(row[4] for row in selected),transform,errors,selected))
    if not solutions:
        return None
    solutions.sort(key=lambda row:row[0])
    score,transform,errors,selected=solutions[0]
    for other,guess,_,_ in solutions[1:]:
        if other>score+12:
            break
        if any(math.dist(mapped(transform,p),mapped(guess,p))*ground_factor>85
               for p in ((0,0),(image.width,image.height))):
            return None
    return transform,errors,[dict(candidate=i+1,ref=targets[j][0]) for i,j,_,_,_ in selected]


def align_surveyed_centerlines(image, axes, geo, coarse, matches, ground_factor):
    """Use three verified centerlines when charted endpoints are cropped or displaced."""
    import cv2
    import numpy as np

    if len(matches)<3:
        return None
    mask=cv2.inRange(cv2.cvtColor(np.asarray(image),cv2.COLOR_RGB2GRAY),0,114)
    glyphs=runway_end_labels(mask,axes)
    targets=dict(runway_controls(geo))
    layout=[]
    evidence=0
    for match in matches:
        ref=match['ref']
        a=axes[match['candidate']-1]
        source,stroke=measure_runway_stroke(mask,a)
        if stroke is None:
            return None
        target=np.asarray(targets[ref])
        initial=np.asarray([mapped(coarse,p) for p in source])
        if np.linalg.norm(initial-target)>np.linalg.norm(initial-target[::-1]):
            source=source[::-1]
            a=a[::-1]
        scores=[runway_label_score(glyphs,a[i],a[1-i],name) for i,name in enumerate(ref.split('/'))]
        if any(score is not None and score<=.24 for score in scores):
            evidence+=1
        s=np.asarray(source)
        direction=target[1]-target[0]
        direction/=np.linalg.norm(direction)
        layout.append((s,target,direction))
    if evidence<2:
        return None
    orientation=0j
    for source,_,direction in layout:
        dx,dy=source[1]-source[0]
        image_axis=complex(dx,-dy)
        orientation+=complex(*direction)*image_axis.conjugate()*abs(image_axis)
    if not orientation:
        return None
    rotation=orientation/abs(orientation)
    if abs(math.degrees(math.atan2((rotation/coarse[0]).imag,(rotation/coarse[0]).real)))>2:
        return None
    size=max(image.size)
    origin=np.mean([target.mean(axis=0) for _,target,_ in layout],axis=0)
    equations,positions=[],[]
    for source,target,direction in layout:
        normal=np.array([-direction[1],direction[0]])
        x,y=source.mean(axis=0)
        midpoint=rotation*complex(x,-y)
        equations.append([normal@np.array([midpoint.real,midpoint.imag])/size,*normal])
        positions.append(normal@(target.mean(axis=0)-origin))
    if np.linalg.cond(equations)>80:
        return None
    scale,x,y=np.linalg.lstsq(equations,positions,rcond=None)[0]
    scale/=size
    if not .92<=scale/abs(coarse[0])<=1.08:
        return None
    transform=rotation*scale,complex(*(origin+np.array([x,y])))
    across,along=[],[]
    inverse=1/transform[0]
    for source,target,direction in layout:
        delta=np.asarray([mapped(transform,p) for p in source])-target
        across.extend(np.abs(delta@np.array([-direction[1],direction[0]]))*ground_factor)
        endpoint_errors=np.abs(delta@direction)*ground_factor
        # Trimmed or drawn-over endpoints may differ; the surveyed centerline is the anchor.
        length=np.linalg.norm(target[1]-target[0])*ground_factor
        if max(endpoint_errors)>min(150,length*.10):
            return None
        along.extend(endpoint_errors)
        landing=(target[0]+(target[1]-target[0])*np.linspace(.15,.85,25)[:,None])
        in_image=(landing[:,0]+1j*landing[:,1]-transform[1])*inverse
        cols,rows=np.rint(in_image.real).astype(int),np.rint(-in_image.imag).astype(int)
        valid=(rows>=0)&(rows<mask.shape[0])&(cols>=0)&(cols<mask.shape[1])
        if not np.all(valid) or np.mean(mask[rows,cols]!=0)<.92:
            return None
    rms=math.sqrt(sum(error*error for error in across)/len(across))
    if rms>20 or max(across)>35 or np.median(along)>45:
        return None
    return transform,dict(method='runway-match',usable=True,matches=matches,
                          rms_m=round(rms,1),max_m=round(float(max(across)),1),
                          metric='centerline',longitudinal_max_m=round(float(max(along)),1))


def align(shapes, geo, size, controls, labelled_image=None):
    import numpy as np
    width,height=size
    ground_factor=math.cos(math.radians((geo['bounds']['min_lat']+geo['bounds']['max_lat'])/2))
    axes=[coords for kind,typ,coords in shapes if kind=='runway'][:24]
    known=runway_controls(geo)
    diagnostics={}
    if controls:
        source=[(p['image'][0]*width,p['image'][1]*height) for p in controls]
        target=[project(*p['geo']) for p in controls]
        b=geo['bounds']
        if any(not b['min_lon']<=p['geo'][0]<=b['max_lon'] or not b['min_lat']<=p['geo'][1]<=b['max_lat'] for p in controls):
            raise ValueError('Select control points within the airport extent')
        if len(source)<3 or np.linalg.svd(np.array(source)-np.mean(source,axis=0),compute_uv=False)[1]<max(size)*.012:
            raise ValueError('Use at least three well separated, non-collinear control points')
        transform=similarity(source,target)
        errors=[math.dist(mapped(transform,p),q)*ground_factor for p,q in zip(source,target)]
        method='manual';matches=[]
    elif len(axes)>=3 and len(known)>=3:
        a=np.array(axes);g=np.array([ends for _,ends in known]);candidates={}
        for axis in axes:
            for _,ends in known:
                for target_ends in (ends,ends[::-1]):
                    guess=similarity(axis,target_ends)
                    scale,shift=guess
                    if not .1<=abs(scale)*ground_factor<=80:
                        continue
                    z=scale*(a[:,:,0]-1j*a[:,:,1])+shift
                    predicted=np.stack([z.real,z.imag],axis=2)
                    direct=np.linalg.norm(predicted[:,None]-g[None],axis=-1).max(axis=-1)
                    reverse=np.linalg.norm(predicted[:,None]-g[None,:,::-1],axis=-1).max(axis=-1)
                    costs=np.minimum(direct,reverse)*ground_factor
                    used_a=set();used_g=set();pairs=[]
                    for i,j in sorted(zip(*np.where(costs<165)),key=lambda ij:costs[ij]):
                        if i not in used_a and j not in used_g:
                            used_a.add(i);used_g.add(j);pairs.append((int(i),int(j),bool(reverse[i,j]<direct[i,j])))
                    if len(pairs)>=3:
                        candidates[tuple(sorted(pairs))]=True
        solutions=[]
        for pairs in candidates:
            source=[point for i,j,reverse in pairs for point in axes[i]]
            target=[point for i,j,reverse in pairs for point in (known[j][1][::-1] if reverse else known[j][1])]
            guess=similarity(source,target)
            errors=[math.dist(mapped(guess,p),q)*ground_factor for p,q in zip(source,target)]
            if max(errors)<=165:
                solutions.append((len(pairs),sum(e*e for e in errors)/len(errors),guess,pairs,errors))
        if not solutions:
            return None, {'method':'none','usable':False,'message':'No consistent runway match. Set manual control points.'}
        solutions.sort(key=lambda s:(-s[0],s[1]));count,loss,transform,pairs,errors=solutions[0]
        if len(solutions)>1 and solutions[1][0]==count and solutions[1][1]<loss+400:
            if math.dist(mapped(transform,(width/2,height/2)),mapped(solutions[1][2],(width/2,height/2)))*ground_factor>50:
                return None, {'method':'none','usable':False,'message':'Several runway matches fit. Set manual control points.'}
        method='runway-match';matches=[dict(candidate=i+1,ref=known[j][0]) for i,j,_ in pairs]
    elif labelled_image is not None and 1<=len(known)<=2:
        widths={f['properties']['ref']:width for f in geo['features']
                if (width:=f['properties'].get('width_m',0))>0}
        labelled = align_labelled_runways(labelled_image,axes,known,widths,ground_factor)
        if labelled is None:
            return None, {'method':'none','usable':False,'message':'The printed runway end labels could not be matched unambiguously.'}
        transform,errors,matches,diagnostics=labelled
        method='runway-match'
    else:
        return None, {'method':'none','usable':False,'message':'No reliable surveyed runway match. Set manual control points.'}
    rms=math.sqrt(sum(e*e for e in errors)/len(errors))
    usable=.1<=abs(transform[0])*ground_factor<=80 and rms<=(45 if controls else 80) and max(errors)<=(80 if controls else 165)
    return transform, dict(method=method,usable=usable,rms_m=round(rms,1),max_m=round(max(errors),1),**diagnostics,
                           matches=matches,matrix=[[z.real,z.imag] for z in transform],controls=controls,
                           message='Review the alignment before accepting geometry.' if usable else 'Alignment error exceeds the review limit.')


def osm_masks(geo, transform, size):
    import cv2
    import numpy as np
    masks={key:np.zeros((size[1],size[0]),dtype=np.uint8) for key in (*KINDS,'aerodrome')}
    def pixels(coords):
        page=[(complex(*project(*p))-transform[1])/transform[0] for p in coords]
        return np.array([(round(p.real),round(-p.imag)) for p in page],dtype=np.int32)
    for feature in geo['features']:
        kind=feature['properties']['feature'];g=feature['geometry']
        if kind not in masks or g['type']=='Point':continue
        mask=masks[kind]
        if g['type']=='LineString':
            scale=abs(transform[0])*math.cos(math.radians(g['coordinates'][0][1]))
            width=physical_width(feature) or (40 if kind=='runway' else 20)
            cv2.polylines(mask,[pixels(g['coordinates'])],False,255,max(3,round(width/scale)))
        else:
            for polygon in [g['coordinates']] if g['type']=='Polygon' else g['coordinates']:
                cv2.fillPoly(mask,[pixels(ring) for ring in polygon],255)
    return masks


def classify(shapes, transform, alignment, geo, size):
    import cv2
    import numpy as np
    masks=osm_masks(geo,transform,size) if transform else None
    candidates=[]
    airport_mask=masks['aerodrome'] if masks else None
    has_perimeter=airport_mask is not None and np.any(airport_mask)
    width,height=size
    for index,(kind,typ,outline) in enumerate(shapes):
        geographic=None;status='uncertain';reason='Geographic alignment required';coverage=None
        if transform:
            coords=[unproject(*mapped(transform,p)) for p in outline]
            if all(coordinate(p) for p in coords) and (typ!='Polygon' or ring_ok(coords)):
                coords=[[round(x,7),round(y,7)] for x,y in coords]
                geographic=dict(type=typ,coordinates=coords if typ=='LineString' else [coords])
                outline_px=np.round(outline).astype(np.int32)
                x,y,w,h=cv2.boundingRect(outline_px);margin=4
                x,y=max(0,x-margin),max(0,y-margin);w,h=min(width-x,w+2*margin),min(height-y,h+2*margin)
                if w<=0 or h<=0:continue
                mask=np.zeros((h,w),dtype=np.uint8)
                local=outline_px-np.array([x,y],dtype=np.int32)
                if typ=='LineString':cv2.polylines(mask,[local],False,255,3)
                else:cv2.fillPoly(mask,[local],255)
                region=mask>0;area=np.count_nonzero(region)
                if not area:continue
                def cover(k):return float(np.count_nonzero(masks[k][y:y+h,x:x+w][region]))/area
                same=max(cover(k) for k in ('building','terminal','hangar')) if kind=='building' else cover(kind)
                coverage=round(same,2)
                different=max(cover(k) for k in KINDS if k!=kind and not (kind=='building' and k in ('terminal','hangar')))
                inside=not has_perimeter or cover('aerodrome')>=.92
                if not alignment['usable']:
                    reason='Alignment error too high'
                elif same>=.70:
                    status,reason='matched','Corresponding OSM geometry'
                elif same>=.10 or different>=.35:
                    status,reason='conflict','Overlaps a mapped feature or differs from OSM'
                elif not inside or kind=='runway':
                    reason='Outside mapped airport or unmatched runway axis'
                elif not has_perimeter:
                    reason='No mapped airport perimeter to verify the candidate'
                else:
                    status,reason='proposed','Possible addition inside the airport perimeter'
            else:reason='The extracted outline is not a valid geographic shape'
        # Stable within a specific upload and page, independent of OSM overlap results.
        identity=sha256(encoded([kind,typ,[[round(x,2),round(y,2)] for x,y in outline]])).hexdigest()[:20]
        candidates.append(dict(id=identity,number=index+1,kind=kind,status=status,reason=reason,
                               coverage=coverage,outline=outline,geometry=geographic,
                               shape=sha256(encoded(geographic)).hexdigest() if geographic else None))
    return candidates


def analyze(raw, format, page, geo, controls=()):
    import cv2
    cv2.setNumThreads(1)
    cv2.setRNGSeed(0)
    image,page_count,vectors=read_diagram(raw,format,page)
    shapes=structural_shapes(image,vectors)
    if geo:transform,alignment=align(shapes,geo,image.size,controls)
    else:transform,alignment=None,{'method':'none','usable':False,'message':'Fetch the OSM source to compare geometry.'}
    candidates=classify(shapes,transform if alignment['usable'] else None,alignment,geo,image.size)
    buffer=io.BytesIO();image.save(buffer,format='PNG',optimize=True)
    return buffer.getvalue(), dict(page=page,pages=page_count,width=image.width,height=image.height,
        method='vector + raster' if vectors else 'raster', alignment=alignment,candidates=candidates)


def approved_geometry(geo, analysis, approved, reference):
    if not analysis['alignment']['usable'] or not reference['rights'] or not reference['license'] or not reference['source']:
        raise ValueError('Approval requires a usable alignment and documented redistribution rights')
    candidates={c['id']:c for c in analysis['candidates'] if c['status']=='proposed' and c['geometry']}
    additions=[]
    for identity,decision in sorted(approved.items()):
        candidate=candidates.get(identity)
        kind=decision['kind']
        if (not candidate or decision['shape']!=candidate['shape']
                or kind not in (('building','hangar','terminal') if candidate['kind']=='building' else (candidate['kind'],))):
            raise ValueError('An approved addition is stale or conflicts with OSM. Review it again.')
        additions.append(dict(type='Feature',id='diagram/'+identity,geometry=candidate['geometry'],
            properties=dict(feature=kind,source='approved airport diagram',source_id=reference['id'])))
    features=[*geo['features'],*additions]
    return {**geo,'features':features,'bounds':bounds_of(features),
        'counts':dict(Counter(f['properties']['feature'] for f in features)),
        'diagram_source':dict(source=reference['source'],license=reference['license'],edition=reference['edition'],page=analysis['page'],sha256=reference['file']['sha256'],reviewed_features=len(additions))}


FAA_RUNWAY_SOURCE = 'https://nfdc.faa.gov/webContent/28DaySub/extra/29_Oct_2026_APT_CSV.zip'


def surveyed_runways(icao, archive):
    """Return surveyed FAA runway ends, independent of any base map."""
    import csv
    from collections import defaultdict
    from zipfile import ZipFile

    with ZipFile(archive) as data, data.open('APT_BASE.csv') as raw:
        airports = {row['SITE_NO'] for row in csv.DictReader(io.TextIOWrapper(raw, encoding='utf-8-sig'))
                    if row['ICAO_ID'] == icao and row['ARPT_STATUS'] == 'O'}
        if len(airports) != 1:
            return []
        widths = {}
        if 'APT_RWY.csv' in data.namelist():
            with data.open('APT_RWY.csv') as runway_file:
                for row in csv.DictReader(io.TextIOWrapper(runway_file, encoding='utf-8-sig')):
                    if row['SITE_NO'] in airports and row['RWY_WIDTH'].isdigit() and int(row['RWY_WIDTH'])>0:
                        widths[row['RWY_ID']]=int(row['RWY_WIDTH'])*.3048
        ends = defaultdict(dict)
        thresholds = defaultdict(dict)
        with data.open('APT_RWY_END.csv') as runway_file:
            for row in csv.DictReader(io.TextIOWrapper(runway_file, encoding='utf-8-sig')):
                if row['SITE_NO'] not in airports or not row['LAT_DECIMAL'] or not row['LONG_DECIMAL']:
                    continue
                coords = [float(row['LONG_DECIMAL']), float(row['LAT_DECIMAL'])]
                if coordinate(coords):
                    ends[row['RWY_ID']][row['RWY_END_ID']] = coords
                lon=row.get('LONG_DISPLACED_THR_DECIMAL')
                lat=row.get('LAT_DISPLACED_THR_DECIMAL')
                if lon and lat and coordinate(point:=[float(lon),float(lat)]):
                    thresholds[row['RWY_ID']][row['RWY_END_ID']]=point
    return [dict(geometry=dict(type='LineString',coordinates=[points[end] for end in ref.split('/')]),
                 properties=dict(feature='runway',ref=ref,width_m=widths.get(ref,0),
                                 thresholds=[thresholds[ref].get(end) for end in ref.split('/')]))
            for ref,points in sorted(ends.items()) if len(points)==2 and set(ref.split('/'))==set(points)]


def prepare_overlay(raw, airport, runways, controls=()):
    """Build one transparent north-up raster and its Mercator extent."""
    import cv2

    cv2.setNumThreads(1)
    cv2.setRNGSeed(0)
    white,_,_=read_diagram(raw,'png',1)
    with Image.open(io.BytesIO(raw)) as source:
        source.thumbnail((1800,1800),Image.Resampling.LANCZOS)
        rgba=ImageOps.exif_transpose(source).convert('RGBA')
    if rgba.getchannel('A').getextrema()!=(0,255):
        raise ValueError('Use a diagram PNG with a transparent background and solid markings')
    # The pavement layer uses numbered runway axes, excluding separate water/compass facilities.
    numbered=[runway for runway in runways
              if all(RUNWAY_END.fullmatch(end) for end in runway['properties']['ref'].split('/'))]
    if numbered:
        runways=numbered
    # Control points can also place airports outside the FAA survey.
    extent=bounds_of(runways) if runways else {
        'min_lon':airport['longitude']-.15,'max_lon':airport['longitude']+.15,
        'min_lat':airport['latitude']-.12,'max_lat':airport['latitude']+.12}
    if controls:
        extent={key:value+(-.05 if key.startswith('min_') else .05) for key,value in extent.items()}
    shapes=[] if controls else structural_shapes(white,[])
    geo=dict(bounds=extent,features=runways)
    transform,fit=align(shapes,geo,rgba.size,controls,white)
    if not controls and (not fit['usable'] or fit['rms_m']>45 or fit['max_m']>80):
        ground=math.cos(math.radians((extent['min_lat']+extent['max_lat'])/2))
        axes=[points for kind,_,points in shapes if kind=='runway'][:24]
        fallback=align_overlay_geometry(white,axes,runways,ground)
        if fallback:
            transform,errors,matches=fallback
            fit=dict(method='runway-match',usable=True,matches=matches,
                     rms_m=round(math.sqrt(sum(e*e for e in errors)/len(errors)),1),max_m=round(max(errors),1))
        elif transform:
            centerlines=align_surveyed_centerlines(white,axes,geo,transform,fit.get('matches',[]),ground)
            if centerlines:
                transform,fit=centerlines
    if not fit['usable'] or fit['rms_m']>45 or fit['max_m']>80:
        raise ValueError(fit['message'] if not fit['usable'] else 'Runway match exceeds the overlay accuracy limit.')
    width,height=rgba.size
    corners=[mapped(transform,p) for p in ((0,0),(width,0),(0,height),(width,height))]
    left,right=min(x for x,_ in corners),max(x for x,_ in corners)
    bottom,top=min(y for _,y in corners),max(y for _,y in corners)
    meters_per_pixel=max(right-left,top-bottom)/800
    if not 0<meters_per_pixel<=120:
        raise ValueError('Diagram footprint exceeds airport overlay limits')
    size=(math.ceil((right-left)/meters_per_pixel),math.ceil((top-bottom)/meters_per_pixel))
    a=meters_per_pixel/transform[0]
    c=(complex(left,top)-transform[1])/transform[0]
    raster=rgba.transform(size,Image.Transform.AFFINE,
        (a.real,a.imag,c.real,-a.imag,a.real,-c.imag),Image.Resampling.BICUBIC)
    crop=raster.getchannel('A').getbbox()
    if not crop:raise ValueError('Diagram has no visible airport')
    x0,y0,x1,y1=crop
    bounds=dict(min_x=left+x0*meters_per_pixel,min_y=top-y1*meters_per_pixel,
                max_x=left+x1*meters_per_pixel,max_y=top-y0*meters_per_pixel)
    x,y=project(airport['longitude'],airport['latitude'])
    if not bounds['min_x']-2500<=x<=bounds['max_x']+2500 or not bounds['min_y']-2500<=y<=bounds['max_y']+2500:
        raise ValueError('Diagram footprint does not match the airport position')
    raster=raster.crop(crop)
    runway_paths=[]
    for feature in runways:
        points=[[(x-bounds['min_x'])/meters_per_pixel,(bounds['max_y']-y)/meters_per_pixel]
                for x,y in (project(*p) for p in feature['geometry']['coordinates'])]
        if all(0<=x<=raster.width and 0<=y<=raster.height for x,y in points):
            runway_paths.append(dict(ref=feature['properties']['ref'],points=points))
    out=io.BytesIO()
    raster.save(out,format='PNG',optimize=True)
    return out.getvalue(),dict(width=raster.width,height=raster.height,rendering_bounds=bounds,
        runways=runway_paths),{key:fit[key] for key in ('method','rms_m','max_m','matches','metric','longitudinal_max_m') if key in fit}
