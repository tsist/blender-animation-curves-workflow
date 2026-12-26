"""Blender viewport only. Screen-space symbols anchored at evaluated world positions."""
import math,bpy,blf,gpu
from mathutils import Vector
from bpy_extras.view3d_utils import location_3d_to_region_2d
if __package__:
    from ..fullbody_pose import overlay_gpu as overlay
else:
    from animation_curves_workflow_addon.fullbody_pose import overlay_gpu as overlay
from pathlib import Path

ORANGE=(1.,.64,.12,1.)
WHITE=(.94,.98,1.,1.)
MUTED=(.65,.75,.80,1.)
BLUE=(.29,.83,1.,1.)
MINT=(.26,.94,.69,1.)
PINK=(.98,.45,.86,1.)
WARN=(1.,.39,.23,1.)
INK=(.046,.079,.116,.95)
BG=(.023,.043,.064,.98)
FONT=None
def reset_font():
    # Blender invalidates BLF handles when reading another .blend in the same process.
    global FONT
    FONT=None
def fmt(v):
    return '—' if v is None else f'{v*100:+.1f}'
def coords(p):return '—' if p is None else '  '.join(f'{x*1000:.1f}' for x in p)
def rail_label(load, side='L'):
    hand_name = '右掌' if side == 'R' else '左掌'
    state=load['state']
    if state in ('optional','required') and load['max_bw'] is not None:
        name=f'{hand_name}需承重' if state=='required' else f'{hand_name}可卸力'
        return name+'  %.1f–%.1f%%'%(100*load['min_bw'],100*load['max_bw'])
    return {'infeasible':f'加{hand_name}仍无解','off':f'{hand_name}未计入','unknown':'扶栏待核'}.get(state,'扶栏待核')
def foot(t):
    hand={'LR':'双掌','R':'右掌','L':'左掌'}.get(t.get('hands'))
    foot={'LR':'双脚','R':'右脚','L':'左脚'}.get(t.get('feet'))
    knees={'LR':'双膝','R':'右膝','L':'左膝'}.get(t.get('knees'))
    seat={'LR':'坐面','R':'右坐面','L':'左坐面'}.get(t.get('seat'))
    return '+'.join(x for x in (hand,knees,seat,foot) if x) or {'airborne':'腾空','multiplane':'跨平面'}.get(t['state'],'待确认')
def draw(t,settings,original,stale,*,cached=False):
    global FONT
    if FONT is None:
        FONT = 0
        for candidate in (
            Path('C:/Windows/Fonts/msyh.ttc'),
            Path('C:/Windows/Fonts/msyhbd.ttc'),
            Path('C:/Windows/Fonts/simhei.ttf'),
            Path('C:/Windows/Fonts/simsun.ttc'),
        ):
            if candidate.exists():
                loaded = blf.load(str(candidate))
                if loaded >= 0:
                    FONT = loaded
                    break
        blf.size(FONT,14)
        if min(blf.dimensions(FONT,'COM 65'))<=0:raise RuntimeError('missing balance labels')
    ctx=bpy.context
    region=ctx.region;rv=ctx.region_data
    if not region or not rv:return
    width,height=region.width,region.height
    if height<170 or width<160:return
    u=min(1.4,max(.82,height/740))*settings.size
    shader=gpu.shader.from_builtin('UNIFORM_COLOR')
    def batch(mode,pts,color,thick=None):
        if len(pts)<2:return
        gpu.state.blend_set('ALPHA')
        overlay._draw_batch(shader,overlay._build_batch(shader,mode,pts),color,thick)
    def line(pts,color,thick=1.6):batch('LINE_STRIP',pts,color,thick*u)
    def ring(p,r,c,w=2):
        line([(p[0]+r*u*math.cos(i*math.pi/24),p[1]+r*u*math.sin(i*math.pi/24)) for i in range(49)],c,w)
    def fill(pts,c):
        if len(pts)<3:return
        batch('TRIS',[pt for i in range(1,len(pts)-1) for pt in (pts[0],pts[i],pts[i+1])],c)
    def rect(x,y,w,h,c):fill([(x,y),(x+w,y),(x+w,y+h),(x,y+h)],c)
    def label(x,y,word,s=13,c=WHITE):
        blf.size(FONT,max(9,round(s*u)))
        blf.position(FONT,round(x),round(y),0)
        blf.color(FONT,*c);blf.draw(FONT,word)
    def at(x):return location_3d_to_region_2d(region,rv,Vector(x)) if x is not None else None
    def poly(data,mapper,color,alpha):
        pts=[mapper(pt) for pt in data]
        if not pts or any(p is None for p in pts):return
        fill(pts,(*color[:3],alpha));line(pts+[pts[0]],color,1.8)
    def dash(a,b,c,stroke=1.8):
        a,b=Vector(a),Vector(b)
        length=(b-a).length
        if length<.5:return
        d=(b-a)/length
        for j in range(min(400,int(length/(10*u))+1)):
            x=10*j*u
            line([a+x*d,a+min(length,x+5*u)*d],c,stroke)
    def point(p,col,r=6):
        x,y=p
        ring(p,r+1.2,BG,4);ring(p,r,col,2.5)
        line([(x-r*1.4*u,y),(x+r*1.4*u,y)],col,1.6)
        line([(x,y-r*1.4*u),(x,y+r*1.4*u)],col,1.6)
    def diamond(p,r,col):
        x,y=p;v=r*u
        pts=[(x,y+v),(x+v,y),(x,y-v),(x-v,y)]
        fill(pts,col);line(pts+[pts[0]],BG,1.5)
    def head(p):
        x,y=p
        ring(p,13,BG,5);ring(p,13,ORANGE,2.6)
        ring(p,5,BG,5);ring(p,3,ORANGE,6)
        for a,b in [(1,0),(0,1),(-1,0),(0,-1)]:line([(x+a*10*u,y+b*10*u),(x+a*18*u,y+b*18*u)],ORANGE,2.2)
        if settings.labels and not top_view:
            side=1 if x+260*u<width else -1
            end=(x+side*84*u,y+34*u)
            line([(x+side*12*u,y+10*u),(x+side*40*u,y+34*u),end],ORANGE,1.8)
            xx=max(12*u,min(width-124*u,end[0] if side==1 else end[0]-112*u))
            rect(xx,end[1]-15*u,112*u,30*u,BG)
            label(xx+9*u,end[1]-5*u,'质心  '+f"{t['com_world'][2]*100:.1f} cm",13,ORANGE)
    def ground(mapper,small=False):
        if settings.polygon:
            poly(t.get('display_hull',s['hull_world']),mapper,MINT,.13 if not small else .19)
            if not t.get('display_hull') or small or top_view:
                for p in s['contacts']:poly(p['patch'],mapper,MINT,.19 if not small else .26)
        p=mapper(proj) if proj is not None else None
        x=mapper(trend_point) if trend_point and settings.trend else None
        if p is not None:
            if x is not None:
                dash(p,x,PINK,1.4);diamond(x,6 if small else 8,PINK)
            if s['nearest_world'] is not None and m is not None:
                n=mapper(t.get('display_nearest',s['nearest_world']))
                if n is not None:line([p,n],color,1.8)
            point(p,BLUE,5 if small else 7)
        # Optional support target (separate glyph from measured COM & floor projection).
        tgt=t.get('support_target')
        if tgt is not None:
            tp=mapper(tgt)
            if tp is not None:
                diamond(tp,5 if small else 6,(1.,.85,.25,1.))
                ring(tp,8 if small else 10,(1.,.85,.25,.9),1.4)
    s=t['support'];m=s['margin_m']
    lead=t.get('landing_trend') or {}
    forecast=lead.get('status')=='estimated'
    proj=t['projected_com']
    trend_z=proj[2] if proj is not None else 0.
    trend_point=[*lead['predicted_xy_m'],trend_z] if forecast else t['xcom']
    color=MUTED if m is None else MINT if m>=0 else WARN
    rail_side=(t.get('rail') or {}).get('side','L')
    rail_hand_label='右掌' if rail_side=='R' else '左掌'
    main=at(t['com_world']);floor=at(proj)
    top_view=main is not None and floor is not None and (main-floor).length<3*u
    prior=gpu.state.blend_get()
    try:
        gpu.state.blend_set('ALPHA')
        if cached and stale:
            # The sidebar holds a historical row, unlike a live observer
            # which may have a fresh centre but no reliable time series.
            pad = max(20*u, next((r.width for r in ctx.area.regions if r.type == 'TOOLS'), 0) + 18*u)
            top = height - 86*u
            rect(pad, top-78*u, 231*u, 78*u, INK)
            rect(pad, top-3*u, 231*u, 3*u, WARN)
            label(pad+14*u,top-32*u,'重心读数已过期',16,WARN)
            label(pad+14*u,top-58*u,'请重新检测当前姿势或整段动作',12,WHITE)
            return
        if settings.project:
            if main is not None and floor is not None:
                dash(main,floor,BG,4.5);dash(main,floor,ORANGE,1.8)
            ground(at)
            if not stale and t.get('rail',{}).get('points') and settings.polygon:
                patch=t['rail']['points']
                pos=at(patch[0])
                color_hand=MINT if t['rail_loads']['state'] in ('required','optional') else WARN
                poly(patch,at,color_hand,.38)
                if pos is not None:
                    ring(pos,9,color_hand,2)
                    if settings.labels:
                        x,y=pos
                        line([pos,(x+24*u,y+34*u)],color_hand)
                        rect(x+23*u,y+27*u,50*u,23*u,BG)
                        label(x+28*u,y+34*u,rail_hand_label,12,color_hand)
            if settings.polygon and not top_view:
                for c in t.get('contacts_world',()):
                    if c['surface']!='seat' and not t.get('terrain'):continue
                    poly(c['patch'],at,ORANGE,.35)
                    if proj:
                        a=at(c['point']);b=at([*c['point'][:2],proj[2]])
                        if a is not None and b is not None:dash(a,b,MINT)
            if floor is not None and settings.labels and not top_view:
                x,y=floor
                line([(x+7*u,y-6*u),(x+50*u,y-27*u),(x+62*u,y-27*u)],BLUE,1.4)
                rect(x+62*u,y-40*u,66*u,26*u,BG);label(x+69*u,y-32*u,'地面投影',12,BLUE)
        if original and settings.compare:
            anchor=at(original['com_world'])
            if anchor is not None and main is not None and (anchor-main).length>4:
                ring(anchor,9,WHITE,1.75);dash(anchor,main,WHITE,1)
        if stale and main is not None:
            sx = max(12*u, min(width - 148*u, main[0]-68*u))
            sy = min(height-36*u, main[1]+60*u)
            rect(sx,sy,136*u,24*u,BG)
            label(sx+8*u,sy+7*u,'时序已过期 · 需重测',12,WARN)
        if main is not None:head(main)
        if not settings.card or width<530 or height<355:return
        tools_w = 0
        if getattr(ctx, 'area', None) is not None:
            tools_w = next((r.width for r in ctx.area.regions if r.type == 'TOOLS'), 0)
        x0 = max(20*u, tools_w + 18*u)
        top = height - 86*u
        ww = 231*u
        big=settings.map and height>520*u
        hh=(411 if big else 215)*u
        rect(x0,top-hh,ww,hh,INK);rect(x0,top-3*u,ww,3*u,ORANGE)
        def txt(x,y,v,size=13,c=WHITE):label(x0+x*u,top-y*u,v,size,c)
        txt(15,30,'重心检测',16);txt(147,30,('F %g'%t['frame']),14,ORANGE)
        txt(15,55,foot(t)+'支撑' if t['feet'] and not t.get('hands') and 'knees' not in t else foot(t),12 if 'knees' in t else 14,MINT)
        txt(155 if 'knees' in t else 119,55,'时序已过期' if stale else ('接触待核' if t['sliding'] or t['ambiguous'] else '当前采样'),12,WARN if stale else MUTED)
        txt(15,82,'足底余量  cm' if t.get('rail') else '支撑余量  cm',12,MUTED)
        txt(131,82,'落脚预测  cm' if lead else '外推余量  cm',12,MUTED)
        txt(15,112,fmt(m),22,color);txt(131,112,fmt(lead['margin_m'] if forecast else t['xmargin_m']),21,PINK)
        if big:
            cx=x0+ww/2;cy=top-222*u
            rect(x0+13*u,cy-90*u,205*u,180*u,BG)
            points=s['hull_world']+[p for p in (proj,trend_point) if p]
            if points:
                l,b=[min(p[i] for p in points) for i in [0,1]]
                r,a=[max(p[i] for p in points) for i in [0,1]]
                scale=min(164/max(.19,r-l),127/max(.21,a-b))*u
                def overhead(p):return Vector((cx+(p[0]-(l+r)*.5)*scale,cy-5*u+(p[1]-(a+b)*.5)*scale))
                for i in range(-10,11):
                    off=i*scale*.05
                    if abs(off)<101*u:line([(cx+off,cy-90*u),(cx+off,cy+90*u)],(.12,.20,.24,.7),1)
                    if abs(off)<89*u:line([(cx-101*u,cy+off),(cx+101*u,cy+off)],(.12,.20,.24,.7),1)
                ground(overhead,True)
            txt(21,150,'支撑俯视  ·  5 cm / 格',11,MUTED)
            for j,(name,col) in enumerate([('质心',ORANGE),('投影',BLUE),('支撑区',MINT),('外推',PINK)]):
                x=[15,64,113,173][j];rect(x0+x*u,top-336*u,7*u,7*u,col);txt(x+11,337,name,11,col)
        offset=205 if big else 0
        if t.get('rail_loads') and not stale:
            load=t['rail_loads']
            txt(15,151+offset,rail_label(load,side=rail_side),13,MINT if load['state'] in ('optional','required') else MUTED if load['state']=='off' else WARN)
        elif original and settings.compare:
            txt(15,151+offset,'原支撑余量   '+fmt(original['support']['margin_m'])+' cm',12,MUTED)
        else:txt(15,151+offset,'质心高度    %.1f cm'%(t['com_world'][2]*100),12,MUTED)
        n=t['next_support']
        if stale:txt(15,177+offset,'仅显示当前姿势估算',12,WARN)
        elif t['state']=='airborne':txt(15,177+offset,'腾空时不计算支撑余量',12,MUTED)
        elif n:txt(15,177+offset,'对 F%g 落脚区   '%n['frame']+fmt(n['xcom_vs_next_hull_m'])+' cm',12,WHITE)
        elif t.get('handoff'):
            hand=t['handoff']
            if hand['warnings']:txt(15,177+offset,'交接待核 · '+hand['warnings'][0],12,WARN)
            else:txt(15,177+offset,'估算  手 %.1f kg  台面 %.1f kg'%(hand['hand_kg'],hand['table_kg']),12,WHITE)
        elif original and settings.compare:txt(15,177+offset,'原外推余量   '+fmt(original['xmargin_m'])+' cm',12,MUTED)
        elif t.get('terrain'):
            verdict={'feasible':'可行','unknown':'待核','infeasible':'无解'}[t['static_loads']['status']]
            txt(15,177+offset,'负载 %.1f kg   静力 %s'%(t['payload_kg'],verdict),12,
                MINT if verdict=='可行' else WARN)
        else:txt(15,177+offset,'当前帧无换脚预测',12,MUTED)
        if big:txt(15,398,'N 侧栏  /  重心      空格播放',11,MUTED)
    finally:
        gpu.state.line_width_set(1.)
        gpu.state.blend_set(prior)
