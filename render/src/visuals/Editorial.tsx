import React from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import type { EditorialScene, RenderPlan } from "../types";
import { behindStyle, useBehindMasks } from "../layers/Behind";
import type { CameraState } from "../layers/Camera";

const PALETTE = {
  rose: "#AA275C", plum: "#593BB7", blue: "#1760A6",
  amber: "#965818", mono: "#343741",
} as const;
const paper = "#FCFAF5";
const ink = "#191B23";
const font = '"ReelbotCaption", Arial, sans-serif';
const clamp = { extrapolateLeft: "clamp", extrapolateRight: "clamp" } as const;
export const editorialProgress = (elapsed: number, duration: number, fps: number) => {
  const edge = Math.max(1, Math.min(Math.round(fps * .26), Math.floor(duration / 3)));
  return {
    reveal: interpolate(elapsed, [0, edge], [0, 1], clamp),
    opacity: interpolate(elapsed, [0, edge, Math.max(edge + 1, duration - edge), Math.max(edge + 2, duration)], [0,1,1,0], clamp),
  };
};
const smooth = (t: number) => 1 - Math.pow(1 - Math.max(0, Math.min(1, t)), 3);
const short = (s: string | undefined, n: number) => Array.from(s ?? "").slice(0,n).join("");
const headlineSize = (title: string, max: number, unit: number) =>
  Math.max(unit * .036, Math.min(max, (unit * 1.35) / Math.max(13, Array.from(title).length)));
const pathStyle = (accent: string): React.CSSProperties => ({color:accent, fontWeight:800});
const softShadow = "0 9px 28px rgba(14,20,34,0.16)";

function AccentMark({color,size}:{color:string;size:number}) {
  return <svg aria-hidden width={size} height={size} viewBox="0 0 64 64">
    <path d="M9 36L24 51L53 13" fill="none" stroke={color} strokeWidth="7" strokeLinecap="round" strokeLinejoin="round"/>
  </svg>;
}
function SymbolicGraph({accent,unit,reveal}:{accent:string;unit:number;reveal:number}) {
  // An illustration, not implied numerical performance or invented measurements.
  const dash = 160 * (1 - smooth(reveal));
  return <svg aria-hidden width={unit*.23} height={unit*.10} viewBox="0 0 220 96" fill="none">
    <rect x="1" y="1" width="218" height="94" rx="16" fill={accent} fillOpacity=".06" />
    <path d="M18 25H202M18 48H202M18 71H202" stroke={accent} strokeOpacity=".16" strokeDasharray="4 7" />
    <path d="M22 67 C56 64 54 27 89 42 S132 61 151 35 S187 22 199 29" stroke={accent}
      strokeWidth="6" strokeLinecap="round" pathLength={160} strokeDasharray="160" strokeDashoffset={dash}/>
  </svg>;
}
const Card:React.FC<{accent:string;unit:number;index:number;text:string;reveal:number;tilt?:boolean}>=({accent,unit,index,text,reveal,tilt})=>{
  const q=smooth(reveal);
  return <div style={{display:"flex",alignItems:"center",gap:unit*.012,flex:"1 1 0",minWidth:0,
    padding:unit*.014,boxSizing:"border-box",background:"#FFF",borderRadius:unit*.022,
    border:"1px solid #E9E5DF",boxShadow:softShadow,
    transform:`translateY(${(1-q)*unit*.02}px) rotate(${tilt?(index%2===0?-2.2:2.2)*(1-q*.45):0}deg)`,
    opacity:q}}>
    <div style={{flexShrink:0,width:unit*.048,height:unit*.048,borderRadius:unit*.014,display:"grid",placeItems:"center",
      background:accent,color:"#FFF",fontSize:unit*.022,fontWeight:800}}>{String(index+1).padStart(2,"0")}</div>
    <div style={{minWidth:0,fontSize:unit*.028,fontWeight:700,lineHeight:1.13,overflowWrap:"anywhere"}}>{short(text,34)}</div>
  </div>;
};

export const Editorial:React.FC<{plan:RenderPlan;camera:CameraState}>=({plan,camera})=>{
  const frame=useCurrentFrame();
  const {width,height,fps}=useVideoConfig();
  const all=plan.editorial_scenes ?? [];
  const eligible=React.useMemo(()=>all.some(s=>s.behind&&s.template==="hero")?plan.blocks.filter(b=>b.behind):[],[plan.editorial_scenes,plan.blocks]);
  const masks=useBehindMasks(eligible);
  const scene=all.find(s=>frame>=Math.round(s.start*fps)&&frame<Math.round(s.end*fps));
  if (!scene) return null;
  const elapsed=frame-Math.round(scene.start*fps),duration=Math.max(1,Math.round((scene.end-scene.start)*fps));
  const {reveal,opacity}=editorialProgress(elapsed,duration,fps);
  const q=smooth(reveal);
  const unit=Math.min(width,height), portrait=height>=width*.95;
  const accent=PALETTE[scene.accent ?? "rose"] ?? PALETTE.rose;
  const headline=short(scene.headline,64), subtitle=short(scene.subtitle,72);
  const items=(scene.items ?? []).slice(0,3).map(s=>short(s,34)).filter(Boolean);
  // Keep graphics in the side third for landscape or a single top/bottom band
  // for portrait. Planner uses face-aware placement; never cover a whole face by default.
  const side=!portrait&&(scene.placement==="left"||scene.placement==="right");
  const bottom=scene.placement==="bottom";
  const edge=unit*.055;
  const boxWidth=side?Math.min(width*.34,unit*.75):Math.min(width-2*edge,unit*(portrait?.90:1.35));
  const maskBlock=scene.behind&&scene.template==="hero"?eligible.find(b=>b.behind&&
     b.behind.first<=Math.round(scene.start*fps)&&b.behind.last>=Math.round(scene.end*fps)-1&&masks[b.behind.dir]?.length):undefined;
  const mask=maskBlock?behindStyle(maskBlock,frame,masks,camera):{};
  // If an existing matching title already draws the exact text, never double it.
  const duplicate=Boolean(maskBlock?.lines.flat().map(w=>w.text).join(" ").trim()===headline.trim());
  const headFont=headlineSize(headline,unit*(scene.template==="hero"?.09:.055),unit);
  const stagger=(i:number)=>Math.max(0,Math.min(1,(elapsed-i*fps*.055)/(fps*.22)));
  const base:React.CSSProperties={position:"absolute",pointerEvents:"none",fontFamily:font,color:ink,
    width:boxWidth,boxSizing:"border-box",opacity,transform:`translateY(${(1-q)*unit*.025*(bottom?1:-1)}px)`,
    ...(side?{[scene.placement==="right"?"right":"left"]:edge,top:height*.10}:
       {left:(width-boxWidth)/2,[bottom?"bottom":"top"]:bottom?unit*.10:height*.055})};
  const plainHero=Boolean(maskBlock);
  return <AbsoluteFill style={{pointerEvents:"none",...mask}}>
    <div style={base}>
      <div style={{position:"relative",borderRadius:unit*.027,
        background:plainHero?"transparent":paper,border:plainHero?"none":"1px solid #E8E3D9",
        boxShadow:plainHero?"none":softShadow,padding:unit*.023,overflow:"hidden"}}>
        <div style={{position:"absolute",top:0,left:0,right:0,height:unit*.004,background:accent,opacity:.9}}/>
        <div style={{display:"flex",alignItems:"center",gap:unit*.012,marginBottom:unit*.009}}>
          <div style={{height:unit*.006,width:unit*.034,background:accent,borderRadius:unit*.005}}/>
          <div style={{width:unit*.009,height:unit*.009,borderRadius:"50%",border:`2px solid ${accent}`}}/>
          <div style={{height:1,background:accent,opacity:.23,flex:1}}/>
        </div>
        {!duplicate&&<div style={{fontSize:headFont,fontWeight:900,lineHeight:.99,letterSpacing:"-.045em",overflowWrap:"anywhere",
           color:plainHero?accent:ink,textShadow:plainHero?"0 0 3px #fff,0 4px 16px #fff":"none",
           clipPath:`inset(0 ${(1-q)*100}% 0 0)`}}>{headline}</div>}
        {subtitle&&<div style={{fontSize:unit*.028,lineHeight:1.15,marginTop:unit*.012,fontWeight:600,
          color:plainHero?"white":"#57565D",overflowWrap:"anywhere"}}>{subtitle}</div>}
        {scene.template==="hero"&&<svg aria-hidden width={boxWidth-unit*.046} height={unit*.023} viewBox="0 0 400 24" preserveAspectRatio="none">
          <path d="M4 18 Q125 2 220 9 T396 3" pathLength="100" fill="none" stroke={accent} strokeWidth="4.5"
            strokeLinecap="round" strokeDasharray="100" strokeDashoffset={100*(1-q)} />
        </svg>}
        {scene.template==="cards"&&items.length>0&&<div style={{display:"flex",flexDirection:side?"column":"row",gap:unit*.01,marginTop:unit*.022,marginBottom:unit*.006}}>
          {items.map((text,i)=><Card key={i} text={text} index={i} reveal={stagger(i+1)} accent={accent} unit={unit} tilt/>)}
        </div>}
        {scene.template==="chart"&&<div style={{display:"flex",alignItems:"center",gap:unit*.019,marginTop:unit*.018}}>
          <SymbolicGraph accent={accent} unit={unit} reveal={stagger(1)}/>
          <div style={{display:"flex",flexDirection:"column",gap:unit*.009,flex:1,minWidth:0}}>
          {items.map((s,i)=><div key={i} style={{...pathStyle(accent),opacity:smooth(stagger(i+1)),fontSize:unit*.028,lineHeight:1.1,overflowWrap:"anywhere"}}>{s}</div>)}
          </div></div>}
        {scene.template==="compare"&&items.length>0&&<div style={{display:"flex",gap:unit*.009,flexDirection:side?"column":"row",marginTop:unit*.018}}>
          {items.map((s,i)=><div key={i} style={{display:"flex",alignItems:"center",gap:unit*.012,background:"#FFF",borderRadius:unit*.016,flex:"1 1 0",minWidth:0,
            border:`1px solid ${accent}35`,padding:unit*.014,opacity:smooth(stagger(i+1))}}>
            <AccentMark color={accent} size={unit*.034}/><div style={{fontWeight:700,fontSize:unit*.028,lineHeight:1.1,overflowWrap:"anywhere"}}>{s}</div></div>)}
        </div>}
        {scene.template==="cta"&&items[0]&&<div style={{display:"flex",alignItems:"center",background:"#FFF",border:`2px solid ${accent}`,borderRadius:unit*.021,
          padding:unit*.014,gap:unit*.013,marginTop:unit*.018}}>
          <svg aria-hidden width={unit*.046} height={unit*.046} viewBox="0 0 48 48" fill="none"><path d="M7 9h34v24H21L11 41v-8H7z" stroke={accent} strokeWidth="3.5" strokeLinejoin="round"/></svg>
          <div style={{flex:1,minWidth:0,fontWeight:700,fontSize:unit*.032,overflowWrap:"anywhere",color:accent}}>
          {Array.from(items[0]).slice(0,Math.ceil(Array.from(items[0]).length*Math.min(1,elapsed/(fps*.65)))).join("")}
          <span style={{display:"inline-block",width:2,height:unit*.032,marginLeft:3,background:accent,opacity:Math.floor(elapsed/Math.max(1,Math.round(fps*.24)))%2===0?1:0}}/></div>
          <div style={{display:"grid",placeItems:"center",width:unit*.05,height:unit*.05,background:accent,color:"#FFF",borderRadius:"50%",fontSize:unit*.032}}>↗</div>
        </div>}
      </div>
    </div>
  </AbsoluteFill>;
};
