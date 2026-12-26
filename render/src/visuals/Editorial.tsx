import React from "react";
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import type { EditorialScene, RenderPlan } from "../types";
import { behindStyle, useBehindMasks } from "../layers/Behind";
import type { CameraState } from "../layers/Camera";

const PALETTE = {rose:"#AA275C",plum:"#593BB7",blue:"#1760A6",amber:"#965818",mono:"#343741"} as const;
const paper="#FCFAF5", ink="#191B23", font='"ReelbotCaption", Arial, sans-serif';
const clamp={extrapolateLeft:"clamp",extrapolateRight:"clamp"} as const;
export const editorialProgress=(elapsed:number,duration:number,fps:number)=>{
  const edge=Math.max(1,Math.min(Math.round(fps*.24),Math.floor(duration/3)));
  return {reveal:interpolate(elapsed,[0,edge],[0,1],clamp),
    opacity:interpolate(elapsed,[0,edge,Math.max(edge+1,duration-edge),Math.max(edge+2,duration)],[0,1,1,0],clamp)};
};
const smooth=(t:number)=>1-Math.pow(1-Math.max(0,Math.min(1,t)),3);
const short=(s:string|undefined,n:number)=>Array.from(s??"").slice(0,n).join("");
const chars=(s:string)=>Array.from(s).length;
const shadow="0 10px 25px rgba(14,20,34,.25)";
const titleStroke=(unit:number,dark=false):React.CSSProperties=>({WebkitTextStroke:`${unit*(dark?.004:.0017)}px ${dark?ink:paper}`,paintOrder:"stroke fill",textShadow:dark?"0 3px 12px #0008":"0 3px 10px #0003"});
// Montserrat bold Cyrillic can be wide; reserve a conservative glyph width.
// Keep words intact; only an unavoidably long token gets an explicit ellipsis.
export function fitWords(text:string,width:number,max:number,min:number){
 const words=text.trim().split(/\s+/).filter(Boolean);
 const size=Math.max(Math.min(min,max),Math.min(max,width/(Math.max(1,...words.map(chars))*.88)));
 const capacity=Math.max(2,Math.floor(width/(size*.88)));
 return {size,text:words.map(w=>chars(w)>capacity?Array.from(w).slice(0,capacity-1).join("")+"…":w).join(" ")};
}
const wordWrap:React.CSSProperties={overflowWrap:"normal",wordBreak:"normal",hyphens:"none"};
function linesOf(text:string,force=false):string[]{
  const words=text.trim().split(/\s+/);
  if(words.length<2||(!force&&chars(text)<15))return [text];
  let pivot=1;
  for(let i=2;i<words.length;i++)if(Math.abs(chars(words.slice(0,i).join(" "))-chars(text)/2)<Math.abs(chars(words.slice(0,pivot).join(" "))-chars(text)/2))pivot=i;
  return [words.slice(0,pivot).join(" "),words.slice(pivot).join(" ")];
}
function Type({text,unit,width,accent,max=.10,align="left",progress=1,force=false,dark=false}:{text:string;unit:number;width:number;accent:string;max?:number;align?:"left"|"center"|"right";progress?:number;force?:boolean;dark?:boolean}){
 const lines=linesOf(text,force);
 const px=Math.min(unit*max,width/(Math.max(...lines.map(chars),1)*.80));
 return <div style={{fontSize:px,fontFamily:font,fontWeight:900,lineHeight:.94,letterSpacing:"-.055em",textAlign:align,...titleStroke(unit,dark)}}>
 {lines.map((l,i)=><div key={i} style={{color:dark?paper:i===lines.length-1?accent:ink,whiteSpace:"nowrap",clipPath:`inset(0 ${(1-progress)*100}% 0 0)`,...wordWrap}}>{l}</div>)}
 </div>;
}
function Strokes({color,width,unit,progress}:{color:string;width:number;unit:number;progress:number}){
 return <svg aria-hidden width={width} height={unit*.047} viewBox="0 0 420 42" preserveAspectRatio="none" style={{display:"block"}}>
 <path d="M8 29Q124 6 230 20T410 8M297 31l88-11" stroke={paper} strokeWidth="7" fill="none" strokeLinecap="round" opacity=".82"/>
 <path d="M8 29Q124 6 230 20T410 8M297 31l88-11" stroke={color} strokeWidth="4.7" fill="none" strokeLinecap="round" pathLength="100" strokeDasharray="100" strokeDashoffset={100*(1-progress)}/>
 </svg>;
}
function Mark({color,size}:{color:string;size:number}){
 return <svg aria-hidden width={size} height={size} viewBox="0 0 64 64"><path d="M9 36L24 51L53 13" fill="none" stroke={color} strokeWidth="8" strokeLinecap="round" strokeLinejoin="round"/></svg>;
}
function FloatCard({accent,unit,index,text,reveal,width}:{accent:string;unit:number;index:number;text:string;reveal:number;width:number}){
 const q=smooth(reveal),dark=index===1,fill=dark?accent:paper;
 const label=fitWords(text,width-unit*.048-4,unit*.046,unit*.027);
 return <div style={{width,minWidth:0,position:"relative",boxSizing:"border-box",background:fill,color:dark?paper:ink,
 border:`1px solid ${dark?accent:"#FFFFFF"}`,borderRadius:unit*.026,padding:unit*.024,boxShadow:shadow,
 transform:`translateY(${(1-q)*unit*.055}px) rotate(${[-5,3,-2][index]}deg) scale(${.92+.08*q})`,opacity:q}}>
   <div style={{display:"flex",justifyContent:"space-between",alignItems:"center",fontSize:unit*.025,fontWeight:800,color:dark?paper:accent}}>
     <span>{String(index+1).padStart(2,"0")}</span><span style={{display:"block",width:unit*.033,height:unit*.033,borderRadius:"50%",border:"2px solid currentColor"}}/>
   </div>
   <div style={{marginTop:unit*.018,fontSize:label.size,fontWeight:800,lineHeight:1.03,...wordWrap}}>{label.text}</div>
   <div style={{height:unit*.007,width:"50%",background:dark?paper:accent,marginTop:unit*.025,borderRadius:unit*.01,opacity:.72}}/>
 </div>;
}
function Chart({accent,unit,width,reveal,items}:{accent:string;unit:number;width:number;reveal:number;items:string[]}){
 const q=smooth(reveal),stack=width<unit*.64;
 return <div style={{position:"relative",marginTop:unit*.018,background:ink,color:paper,padding:unit*.018,borderRadius:unit*.025,boxShadow:shadow}}>
   <svg aria-hidden width="100%" height={Math.min(unit*.15,width*.28)} viewBox="0 0 400 116" preserveAspectRatio="none" style={{display:"block"}}>
      <path d="M10 28H390M10 58H390M10 88H390" stroke={paper} opacity=".15" strokeDasharray="5 7"/>
      <path d="M26 85 C90 80 100 25 167 45 S239 87 288 50 S337 24 375 25" stroke={paper} strokeOpacity=".25" strokeWidth="14" fill="none" strokeLinecap="round"/>
      <path d="M26 85 C90 80 100 25 167 45 S239 87 288 50 S337 24 375 25" stroke={accent} strokeWidth="9" fill="none" strokeLinecap="round" pathLength="100" strokeDasharray="100" strokeDashoffset={100*(1-q)}/>
      <circle cx="26" cy="85" r="5" fill={paper}/><circle cx="375" cy="25" r="6" fill={paper} opacity={q}/>
   </svg>
   {items.length>0&&<div style={{display:"flex",flexDirection:stack?"column":"row",justifyContent:"space-between",gap:unit*.012,borderTop:"1px solid #ffffff33",paddingTop:unit*.012}}>
   {items.map((s,i)=>{const label=fitWords(s,(width-unit*.05)/(stack?1:Math.max(1,items.length)),unit*(stack?.039:.034),unit*.026);return <span key={i} style={{fontSize:label.size,fontWeight:700,minWidth:0,...wordWrap,opacity:q}}>{label.text}</span>;})}</div>}
 </div>;
}
function Compare({items,accent,unit,width,progress,side}:{items:string[];accent:string;unit:number;width:number;progress:number;side:boolean}){
 return <div style={{display:"flex",flexDirection:side?"column":"row",gap:unit*.016,alignItems:"stretch",marginTop:unit*.018}}>
 {items.map((s,i)=><div key={i} style={{position:"relative",boxSizing:"border-box",padding:unit*.018,flex:side?"none":i===0?"1.3 1 0":"1 1 0",minWidth:0,
   background:i===0?accent:paper,color:i===0?paper:ink,boxShadow:shadow,borderRadius:unit*.014,opacity:smooth(progress),
   transform:`translateY(${(i%2)*unit*.022}px)`}}>
   <div style={{display:"flex",alignItems:"center",justifyContent:"space-between",gap:unit*.01,marginBottom:unit*.016}}>
     <span style={{fontSize:unit*.03,fontWeight:800,opacity:.82}}>{String(i+1).padStart(2,"0")}</span><Mark size={unit*.042} color={i===0?paper:accent}/>
   </div><div style={{fontSize:fitWords(s,(side?width:width/Math.max(1,items.length))-unit*.047,unit*.043,unit*.027).size,lineHeight:1.08,fontWeight:800,...wordWrap}}>{fitWords(s,(side?width:width/Math.max(1,items.length))-unit*.047,unit*.043,unit*.027).text}</div>
 </div>)}</div>;
}

export const Editorial:React.FC<{plan:RenderPlan;camera:CameraState}>=({plan,camera})=>{
 const frame=useCurrentFrame(),{width,height,fps}=useVideoConfig(),all=plan.editorial_scenes??[];
 const eligible=React.useMemo(()=>all.some(s=>s.behind&&s.template==="hero")?plan.blocks.filter(b=>b.behind):[],[plan.editorial_scenes,plan.blocks]);
 const masks=useBehindMasks(eligible);
 const scene=all.find(s=>frame>=Math.round(s.start*fps)&&frame<Math.round(s.end*fps));
 if(!scene)return null;
 const elapsed=frame-Math.round(scene.start*fps),duration=Math.max(1,Math.round((scene.end-scene.start)*fps));
 const {reveal,opacity}=editorialProgress(elapsed,duration,fps),q=smooth(reveal),unit=Math.min(width,height),portrait=height>=width*.95;
 const accent=PALETTE[scene.accent??"rose"]??PALETTE.rose,headline=short(scene.headline,64),subtitle=short(scene.subtitle,72);
 const items=(scene.items??[]).slice(0,3).map(s=>short(s,34)).filter(Boolean);
 const side=scene.placement==="left"||scene.placement==="right",bottom=scene.placement==="bottom",edge=unit*.058;
 const panel=scene.template==="cards"||scene.template==="chart"||scene.template==="compare";
 const lowerPanel=portrait&&panel;
 const boxWidth=side?Math.min(width*(lowerPanel?.66:.36),unit*.77):Math.min(width-2*edge,unit*(portrait?1:1.52));
 const maskBlock=scene.behind&&scene.template==="hero"?eligible.find(b=>b.behind&&b.behind.first<=Math.round(scene.start*fps)&&b.behind.last>=Math.round(scene.end*fps)-1&&masks[b.behind.dir]?.length===b.behind.last-b.behind.first+1):undefined;
 const mask=maskBlock?behindStyle(maskBlock,frame,masks,camera):{};
 const duplicate=Boolean(maskBlock?.lines.flat().map(w=>w.text).join(" ").trim()===headline.trim());
 const masked=Boolean(maskBlock);
 const step=(i:number)=>Math.max(0,Math.min(1,(elapsed-i*fps*.075)/(fps*.24)));
 // A mask is needed before allowing large lettering to intrude into the subject zone.
 // Otherwise honor the planner's explicit edge and keep graphics inside its addressable band.
 const base:React.CSSProperties={position:"absolute",pointerEvents:"none",fontFamily:font,width:boxWidth,color:ink,boxSizing:"border-box",opacity,
 transform:`translateY(${(1-q)*unit*.024*(bottom?1:-1)}px)`,...(side?{[scene.placement==="right"?"right":"left"]:edge,...(lowerPanel?{bottom:height*.16}:{top:height*.14})}:
 {left:(width-boxWidth)/2,...(lowerPanel?{bottom:height*.145}:{[bottom?"bottom":"top"]:bottom?unit*.13:height*(masked?.022:.052)})})};
 const subLabel=fitWords(subtitle,boxWidth,unit*.032,unit*.024);
 const sub=<div style={{fontSize:subLabel.size,fontWeight:800,lineHeight:1.12,marginTop:unit*.016,color:(bottom||lowerPanel)?paper:ink,...titleStroke(unit,bottom||lowerPanel),...wordWrap}}>{subLabel.text}</div>;
 const maxType=side?(lowerPanel?.095:.082):.108;
 const ctaLabel=fitWords(items[0]??"",boxWidth-unit*.22,unit*.043,unit*.028);
 return <AbsoluteFill style={{pointerEvents:"none",...mask}}><div style={base}>
  {scene.template==="hero"&&<>
   {!duplicate&&<Type text={headline} unit={unit} width={boxWidth} accent={accent} max={masked?.155:side?.105:.144} force={masked} align="center" progress={q}/>}
   <Strokes color={accent} width={boxWidth} unit={unit} progress={q}/>{subtitle&&sub}
  </>}
  {scene.template==="cards"&&<>
   <Type text={headline} unit={unit} width={boxWidth} accent={accent} max={maxType} dark={lowerPanel} progress={q}/>
   {items.length>0&&<div style={{display:"flex",flexDirection:side?"column":"row",justifyContent:"space-between",alignItems:side?"flex-start":"flex-end",gap:unit*.014,marginTop:unit*.030}}>
    {items.map((s,i)=><div key={i} style={{zIndex:i===1?2:1,transform:`translate(${side?(i%2)*unit*.017:0}px,${i%2===0?unit*.015:-unit*.008}px)`}}>
     <FloatCard accent={accent} unit={unit} index={i} text={s} reveal={step(i+1)} width={side?boxWidth-unit*.028:(boxWidth-unit*.028)/Math.max(2,items.length)}/>
    </div>)}
   </div>}
  </>}
  {scene.template==="chart"&&<>
   <Type text={headline} unit={unit} width={boxWidth} accent={accent} max={maxType} dark={lowerPanel} progress={q}/>
   <Chart accent={accent} unit={unit} width={boxWidth} reveal={step(1)} items={items}/>
  </>}
  {scene.template==="compare"&&<>
   <Type text={headline} unit={unit} width={boxWidth} accent={accent} max={maxType} dark={lowerPanel} progress={q}/>
   <Compare items={items} accent={accent} unit={unit} width={boxWidth} progress={step(1)} side={side}/>
  </>}
  {scene.template==="cta"&&<>
   <Type text={headline} unit={unit} width={boxWidth} accent={accent} max={side?.085:.125} align="center" dark={bottom} progress={q}/>
   {subtitle&&sub}
   {items[0]&&<div style={{display:"flex",alignItems:"center",background:paper,border:`2px solid ${accent}`,borderRadius:unit*.064,
      padding:unit*.018,gap:unit*.016,marginTop:unit*.025,boxShadow:shadow}}>
     <svg aria-hidden width={unit*.051} height={unit*.051} viewBox="0 0 48 48" fill="none"><path d="M7 9h34v24H21L11 41v-8H7z" stroke={accent} strokeWidth="3.5" strokeLinejoin="round"/></svg>
     <div style={{flex:1,minWidth:0,fontWeight:800,fontSize:ctaLabel.size,...wordWrap,color:accent}}>
       {Array.from(ctaLabel.text).slice(0,Math.ceil(chars(ctaLabel.text)*Math.min(1,elapsed/(fps*.65)))).join("")}
       <span style={{display:"inline-block",width:3,height:unit*.036,marginLeft:3,background:accent,opacity:Math.floor(elapsed/Math.max(1,Math.round(fps*.24)))%2===0?1:0}}/>
     </div><div style={{display:"grid",placeItems:"center",width:unit*.071,height:unit*.071,background:accent,color:paper,borderRadius:"50%",fontSize:unit*.043,flexShrink:0}}>↗</div>
   </div>}
  </>}
 </div></AbsoluteFill>;
};
