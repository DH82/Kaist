"""Versioned timestamp mapping: camera clock (hw_timestamp_ms) when usable, else host arrival time."""
import csv, math
from pathlib import Path
POLICY = 'host_overlap_max_count_reference_nearest_v1'          # host_time_s timeline (fallback, unchanged)
HW_POLICY = 'camera_clock_overlap_max_count_reference_nearest_v2'  # same algorithm on hw_timestamp_ms
DEFAULT_TOL_S = .025
# hw_timestamp_ms is used only when it is RealSense global time (camera clock mapped to the PC clock):
# every row within this distance of host_time_s. Device-internal clocks (counting from 0) fail it -> host_time_s.
HW_MAX_HOST_OFFSET_S = 2.0

# New capture CSV: frame_idx,hw_timestamp_ms,host_time_s,frame_number,is_copy. hw_timestamp_ms is the camera
# clock in PC time, frame_number the camera's own counter, is_copy=1 a row filled with another frame.
COUNTER_POLICY = 'frame_counter_overlap_max_count_reference_nearest_v3'
COUNTER_COLUMNS = ('frame_number', 'is_copy')
SPREAD_LIMIT_S = .015       # largest (latest - earliest) time inside one 4-camera set
CLOCK_STEP_TOL_S = .002     # frame-to-frame time vs frame_number * period
CLOCK_LINE_TOL_S = .003     # distance from the straight time line of one camera
CAPTURE_PERIODS_S = (1/30, 1/15)

def read_rows(src, cam):
    with (Path(src)/f'{cam}_timestamps.csv').open() as f:
        rows=list(csv.DictReader(f))
    ids=[int(r['frame_idx']) for r in rows]
    times=[float(r['host_time_s']) for r in rows]
    if not rows or len(set(ids)) != len(ids) or any(i<0 for i in ids) or any(not math.isfinite(t) for t in times):
        raise ValueError('Invalid/duplicate timestamp entries: '+cam)
    if any(b<a for a,b in zip(times,times[1:])):raise ValueError('Non-monotonic host timestamps: '+cam)
    return {int(r['frame_idx']):r for r in rows}

def sync_times(rows):
    """Per-camera {frame_idx: seconds} used for syncing, and the basis name.

    host_time_s is when a frame reached the PC; USB delivery delay swings from ~60ms to over 1s, so
    frames exposed at the same moment can differ by hundreds of ms there (and get dropped or mis-paired).
    hw_timestamp_ms (global time) follows the camera's exposure clock, so all four cameras are compared
    on it when every camera has valid, non-decreasing values in the PC clock domain."""
    hw = []
    for rs in rows:
        t = {}
        for i, r in rs.items():
            try:
                v = float(r.get('hw_timestamp_ms') or 'nan') / 1000.0
            except ValueError:
                v = float('nan')
            if not math.isfinite(v) or abs(v - float(r['host_time_s'])) > HW_MAX_HOST_OFFSET_S:
                t = None
                break
            t[i] = v
        if t is None:
            break
        ordered = [t[i] for i in sorted(t)]
        if any(b < a for a, b in zip(ordered, ordered[1:])):
            break
        hw.append(t)
    if rows and len(hw) == len(rows):
        return hw, 'hw_timestamp_ms'
    return [{i: float(r['host_time_s']) for i, r in rs.items()} for rs in rows], 'host_time_s'


def frame_stride(frame_times, fps):
    """How many synced frames to step over so the capture is exported at `fps`.

    The cameras record at ~30fps. A lower target (15) keeps every 2nd synced
    frame; the capture rate is measured from the reference timeline (median
    frame gap), so a target equal to the capture rate keeps every frame.
    """
    gaps = sorted(b - a for a, b in zip(frame_times, frame_times[1:]) if b > a)
    if not gaps or not fps or fps <= 0:
        return 1
    return max(1, round(1.0 / gaps[len(gaps) // 2] / fps))


def sync_frames(cam_ts, fps, tol_s):
    """Align cameras using the reference camera's real frame timeline.

    Instead of resampling onto an artificial uniform grid (which drops ~half the
    frames when a fixed grid drifts against ~30fps cameras), use the actual frame
    times of the reference camera (the one with the most frames inside the
    overlap window) as the timeline, and snap every other camera to its nearest
    frame. This preserves full framerate over the whole overlap window.
    When `fps` is lower than the capture rate, every k-th synced frame is kept
    (see frame_stride), so 30fps captures are processed at e.g. 15fps.

    cam_ts: list (per camera) of dict local_idx -> host_time_s
    Returns: list of tuples (one local frame idx per camera), and the frame times.
    """
    cam_sorted = [sorted((t, i) for i, t in ts.items()) for ts in cam_ts]
    overlap_start = max(items[0][0] for items in cam_sorted)
    overlap_end = min(items[-1][0] for items in cam_sorted)
    if overlap_end <= overlap_start:
        raise RuntimeError("No overlapping time window across cameras.")

    def in_window(items):
        return [(t, i) for t, i in items if overlap_start - 1e-9 <= t <= overlap_end + 1e-9]

    # reference = camera with the most real frames spanning the overlap window
    ref = max(range(len(cam_sorted)), key=lambda k: len(in_window(cam_sorted[k])))
    ref_frames = in_window(cam_sorted[ref])

    synced, frame_times = [], []
    for t_ref, _ in ref_frames:
        picks, ok = [], True
        for items in cam_sorted:
            best_i, best_d = None, None
            for tt, idx in items:
                d = abs(tt - t_ref)
                if best_d is None or d < best_d:
                    best_d, best_i = d, idx
            if best_d is None or best_d > tol_s:
                ok = False
                break
            picks.append(best_i)
        if ok:
            synced.append(tuple(picks))
            frame_times.append(t_ref)
    step = frame_stride(frame_times, fps)
    return synced[::step], frame_times[::step]


def is_counter_csv(rows):
    """True for the new capture CSV. Cameras must not mix formats."""
    flags=[all(k in next(iter(rs.values())) for k in COUNTER_COLUMNS) for rs in rows]
    if any(flags) and not all(flags):raise ValueError('Mixed timestamp CSV formats across cameras')
    return bool(rows) and all(flags)

def counter_frames(rs,cam):
    """(real frames [(time s, frame_idx, frame_number)], copy count, period s). Raises on an untrustworthy clock."""
    real,copies=[],0
    for n,i in enumerate(sorted(rs)):
        r=rs[i]
        if i!=n:raise ValueError(f'{cam}: frame_idx must be 0..N-1 (video frame order)')
        try:t,num,copy,host=float(r['hw_timestamp_ms'])/1000.0,int(r['frame_number']),int(r['is_copy']),float(r['host_time_s'])
        except (TypeError,ValueError):raise ValueError(f'{cam}: bad timestamp row {i}') from None
        if copy not in (0,1) or not math.isfinite(t) or abs(t-host)>HW_MAX_HOST_OFFSET_S:raise ValueError(f'{cam}: bad timestamp row {i}')
        if copy:copies+=1
        else:real.append((t,i,num))
    if len(real)<2:raise ValueError(f'{cam}: no real frames')
    steps=[(b[0]-a[0],b[2]-a[2]) for a,b in zip(real,real[1:])]
    if any(dn<=0 for _,dn in steps):raise ValueError(f'{cam}: frame_number is not increasing (camera counter reset?)')
    per=sorted(dt/dn for dt,dn in steps)[len(steps)//2]
    period=min(CAPTURE_PERIODS_S,key=lambda p:abs(p-per))
    worst=max(steps,key=lambda x:abs(x[0]-x[1]*period))
    if abs(worst[0]-worst[1]*period)>CLOCK_STEP_TOL_S:
        raise ValueError(f'{cam}: camera clock is not uniform ({worst[0]*1000:.1f}ms for {worst[1]} frame(s), expected {worst[1]*period*1000:.1f}ms)')
    off=sorted(t-n*period for t,_,n in real);mid=off[len(off)//2]
    if max(off[-1]-mid,mid-off[0])>CLOCK_LINE_TOL_S:raise ValueError(f'{cam}: camera clock drifts {1000*(off[-1]-off[0]):.1f}ms inside the take')
    return real,copies,period

def counter_mapping(rows,cams,fps):
    """New CSV: nearest real frames around the reference camera, checked against SPREAD_LIMIT_S.

    over = every camera has its frame but the set is wider than the limit -> the take fails.
    missing = a camera really lost that frame -> the set is left out and recorded as a gap."""
    data=[counter_frames(rs,c) for rs,c in zip(rows,cams)]
    period=data[0][2]
    if any(abs(d[2]-period)>1e-9 for d in data):raise ValueError('Cameras were captured at different frame rates')
    items=[d[0] for d in data]
    lo=max(x[0][0] for x in items);hi=min(x[-1][0] for x in items)
    if hi<=lo:raise ValueError('No overlapping time window across cameras.')
    inside=[sum(lo-1e-9<=t<=hi+1e-9 for t,_,_ in x) for x in items]
    ref=max(range(len(items)),key=lambda k:inside[k])
    kept,over,missing=[],[],0
    for t,i,num in items[ref]:
        if not lo-1e-9<=t<=hi+1e-9:continue
        pick=[min(x,key=lambda f:abs(f[0]-t)) for x in items]
        if max(abs(f[0]-t) for f in pick)>period/2+1e-9:missing+=1;continue
        times=[f[0] for f in pick];spread=max(times)-min(times)
        if spread>SPREAD_LIMIT_S+1e-9:over.append(spread);continue
        kept.append((num,t,pick,spread))
    step=max(1,round(1.0/(period*fps))) if fps and fps>0 else 1
    # Step on the camera counter, not on list position, so a lost frame does not shift the rest.
    phase=max(range(step),key=lambda p:sum(k[0]%step==p for k in kept)) if kept else 0
    chosen=[k for k in kept if k[0]%step==phase]
    frames,gaps=[],[]
    for f,(num,t,pick,spread) in enumerate(chosen):
        views=[{'camera':c,'raw_camera':cams[c],'raw_idx':i,'host_time_s':float(rows[c][i]['host_time_s']),'hw_timestamp_ms':float(rows[c][i]['hw_timestamp_ms']),'frame_number':n,'residual_ms':(tt-t)*1000,'duplicate_source':False} for c,(tt,i,n) in enumerate(pick)]
        frames.append({'output_idx':f,'pretrim_idx':f,'pretrim_frame':f,'frame':f,'reference_time_s':t,'reference_host_s':t,'raw_indices':[p[1] for p in pick],'host_ms':[v['host_time_s']*1000 for v in views],'hardware_ms':[v['hw_timestamp_ms'] for v in views],'spread_ms':spread*1000,'cameras':views})
        if f and num-chosen[f-1][0]>step:gaps.append({'after_output_idx':f-1,'missing':(num-chosen[f-1][0])//step-1})
    spreads=[k[3] for k in kept]+over
    gate={'status':'FAIL' if over or not frames else 'PASS','limit_ms':SPREAD_LIMIT_S*1000,'max_spread_ms':max(spreads)*1000 if spreads else None,'over_limit_sets':len(over),'missing_sets':missing,'copies':[d[1] for d in data],'lost_frames':[x[-1][2]-x[0][2]+1-len(x) for x in items],'gaps':gaps}
    out={'schema_version':1,'raw_indices':[r['raw_indices'] for r in frames],'hardware_common_clock_verified':False,'policy':COUNTER_POLICY,'sync_tol_ms':SPREAD_LIMIT_S*1000,'reference_camera':ref,'timestamp_basis':'hw_timestamp_ms','clock_domain':'camera_clock_in_pc_time','exposure_semantics':'frame times recorded by the capture platform; not verified against the real exposure','overlap_start':lo,'overlap_end':hi,'frames':frames,'sync_gate':gate}
    if step>1:out.update(target_fps=float(fps),frame_stride=step)
    return out

def source_mapping(src,cams,tol_s=DEFAULT_TOL_S,fps=30):
    rows=[read_rows(src,c) for c in cams]
    if is_counter_csv(rows):return counter_mapping(rows,cams,fps)
    times,basis=sync_times(rows)
    use_hw=basis=='hw_timestamp_ms'
    picks,anchors=sync_frames(times,None,tol_s)
    step=frame_stride(anchors,fps)
    picks,anchors=picks[::step],anchors[::step]
    lo=max(min(t.values()) for t in times);hi=min(max(t.values()) for t in times)
    ref=max(range(len(times)),key=lambda k:sum(lo-1e-9<=t<=hi+1e-9 for t in times[k].values()))
    seen=[set() for _ in cams];frames=[]
    for f,(indices,t) in enumerate(zip(picks,anchors)):
        views=[]
        for c,i in enumerate(indices):
            r=rows[c][i];host=float(r['host_time_s']);hw=r.get('hw_timestamp_ms')
            views.append({'camera':c,'raw_camera':cams[c],'raw_idx':i,'host_time_s':host,'hw_timestamp_ms':float(hw) if hw else None,'residual_ms':(times[c][i]-t)*1000,'duplicate_source':i in seen[c]})
            seen[c].add(i)
        frames.append({'output_idx':f,'pretrim_idx':f,'pretrim_frame':f,'frame':f,'reference_time_s':t,'reference_host_s':t,'raw_indices':list(indices),'host_ms':[v['host_time_s']*1000 for v in views],'hardware_ms':[v['hw_timestamp_ms'] for v in views],'cameras':views})
    out={'schema_version':1,'raw_indices':[list(ids) for ids in picks],'hardware_common_clock_verified':False,'policy':POLICY,'sync_tol_ms':tol_s*1000,'reference_camera':ref,'timestamp_basis':'host_time_s','clock_domain':'unknown','exposure_semantics':'unknown; host timestamps do not certify simultaneous exposures','overlap_start':lo,'overlap_end':hi,'frames':frames}
    # Camera-clock mappings say so; host-time mappings stay byte-identical to earlier runs.
    if use_hw:out.update(policy=HW_POLICY,timestamp_basis='hw_timestamp_ms',clock_domain='realsense_global_time',exposure_semantics='camera frame timestamps (global time); cameras are not hardware-triggered, so exposures can differ by up to half a frame')
    # Recorded only when frames were dropped, so full-rate mappings stay byte-identical to earlier runs.
    if step>1:out.update(target_fps=float(fps),frame_stride=step)
    return out

def trim_mapping(mapping,ts,te,n):
    if len(mapping['frames'])!=n or ts<0 or te<0 or ts+te>=n:raise ValueError('Invalid source mapping/trim')
    out=dict(mapping);out['frames']=[dict(row,output_idx=i,frame=i) for i,row in enumerate(mapping['frames'][ts:n-te])]
    out['raw_indices']=[r['raw_indices'] for r in out['frames']]
    out['trim_history']=mapping.get('trim_history',[])+[{'before':n,'start':ts,'end':te}]
    return out
