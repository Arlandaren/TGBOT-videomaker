import path from 'node:path';
import { EMPTY_PLAN } from './src/types.ts';
const sceneData=[
 {template:'hero',headline:'СИЛА В ДЕТАЛЯХ',subtitle:'Новый взгляд на обычное видео',placement:'top',behind:true},
 {template:'cards',headline:'Три акцента',items:['Текст','Движение','Ритм'],placement:'top'},
 {template:'chart',headline:'Путь к результату',items:['Идея','Монтаж','Финал'],placement:'right'},
 {template:'compare',headline:'Проверь кадр',items:['Читаемость','Композиция'],placement:'left'},
 {template:'cta',headline:'Твой следующий шаг',subtitle:'Сохрани идею и попробуй',items:['ПЛАН'],placement:'bottom'}
];
const editorial_scenes=sceneData.map((x,i)=>({...x,start:i*2,end:i*2+2,accent:'plum'}));
const plan={...EMPTY_PLAN,width:540,height:960,fps:24,duration:10,video:'demo.mp4',audio:null,fontUrl:'demo-font.ttf',editorial_scenes,
 blocks:[{start:0,end:2,position:'top',lines:[],behind:{dir:'masks',first:0,last:47}}],
 preset:{...EMPTY_PLAN.preset,panel:{...EMPTY_PLAN.preset.panel,enabled:false}}};
console.log(JSON.stringify({plan,assetsDir:path.resolve('.proof-assets'),out:path.resolve('.proof-output/editorial-pop.mp4'),jobKey:'editorial-synthetic-proof',concurrency:1,crf:23,x264Preset:'veryfast'}));
