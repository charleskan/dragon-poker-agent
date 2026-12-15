/* Original cut-paper landscapes. No game textures or external requests. */
function scene(kind) {
  const palettes = {
    grass:['#208ca1','#9fe5cd','#ffe9a6','#fff2bd','#77bab0','#388b89','#1e6b69','#0e474d','#0a2d38','#cce999'],
    red:['#9f3a56','#f88859','#ffd199','#fff4b1','#e97655','#bc4a46','#812e3c','#521f39','#25182e','#ffb249'],
    blue:['#283b89','#5e9ee2','#b9ecff','#e5fcff','#85c7ec','#537dbc','#285e9a','#203d70','#142645','#b8f7ff'],
    green:['#15534e','#37a384','#e5e994','#ffffcb','#82c287','#4f9c6b','#237c5f','#0f5248','#072f32','#b7fa93'],
    event:['#462975','#ce6089','#ffbb80','#fff1bd','#bb617c','#95477a','#602e65','#3f204e','#241736','#ff9754'],
    night:['#231c53','#6451a2','#ef87a3','#f9eef8','#a366ab','#664581','#512e6f','#362654','#211931','#ef66b8'],
    moon:['#17455b','#6d9aad','#93dfcf','#fbffcb','#488b98','#347482','#245c67','#12404d','#0c2337','#eaea8d']
  }
  const [top,mid,bottom,sun,far,hill,land,close,ink,bright]=palettes[kind]
  const event=kind==='event'
  const w=event?680:400
  const id='sc-'+kind
  let seed=kind.charCodeAt(0)+kind.length
  function random(){seed=(seed*16807)%2147483647;return seed/2147483647}
  const many=(n,fn)=>Array.from({length:n},(_,i)=>fn(i)).join('')
  const path=(d,color,attr='')=>`<path fill="${color}" d="${d}" ${attr}/>`
  const circle=(x,y,r,color,opacity=1)=>`<circle cx="${x}" cy="${y}" r="${r}" fill="${color}" opacity="${opacity}"/>`
  const group=(x,y,s,body)=>`<g transform="translate(${x} ${y}) scale(${s})">${body}</g>`
  function pine(x,y,s,c) {
    return group(x,y,s,path('M0 -68L-9 -45L-4 -47L-15 -29L-8 -31L-20 -11L-2 -14L-2 3H2V-14L20 -11L8 -31L15 -29L4 -47L9 -45Z',c))
  }
  function forest(y,s,shade,tilt=0) {
    const n=Math.ceil(w/(s*11))+1
    return many(n,i=>pine(i*11*s,y+Math.sin(i/n*3.14)*15+tilt*(i/n-.5),(.45+random()*.75)*s,shade))
  }
  function ridge(y,amp,c) {
    let d='M0 250'
    for(let x=0;x<w+46;x+=23) d+=` L${x} ${Math.round(y-(.25+.75*random())*amp*(.65+.35*Math.cos(x/64)))}`
    return path(d+'V250Z',c)
  }
  function tower(x,y,s,c) {
    return group(x,y,s,path('M-9 3L-8 -37H-12L0 -64L12 -37H8L9 3Z',c)+
      path('M0 -64V-80L22 -74L1 -69V-63M-10 -35H9V-31H-10Z',c)+
      path('M-2 -18v-7q2 -5 4 0v7zm-2 13h2v-6h-2zm6 0h2v-6H2z',bottom))
  }
  function pagoda(x,y,s,c) {
    return group(x,y,s, many(4,i=>{
      const span=17+i*5
      return path(`M${-span} ${-95+i*21}q${span-8} 0 ${span} -12q8 12 ${span} 12l-6 5h-4v16h${-span*2+20}v-16h-5z`,c)
    })+path('M-1 -99v-24h2v24M-15 -30h30v30h-30z',c))
  }
  const sx={grass:142,red:279,blue:112,green:223,event:392,moon:283,night:240}[kind]
  const sy=event?91:78
  const r=event?58:kind==='blue'?24:32
  let art=`<defs>
    <linearGradient id="${id}-sky" x2="0" y2="1"><stop stop-color="${top}"/><stop offset=".38" stop-color="${mid}"/><stop offset=".64" stop-color="${bottom}"/></linearGradient>
    <linearGradient id="${id}-fade" x2="0" y2="1"><stop stop-color="#08121f" stop-opacity="0"/><stop offset=".5" stop-color="#08121f" stop-opacity="0"/><stop offset="1" stop-color="#060e1b" stop-opacity=".96"/></linearGradient>
    <radialGradient id="${id}-light"><stop stop-color="${sun}" stop-opacity=".7"/><stop offset="1" stop-color="${sun}" stop-opacity="0"/></radialGradient>
  </defs><rect width="100%" height="100%" fill="url(#${id}-sky)"/>`
  art+=circle(sx,sy,r*3,`url(#${id}-light)`)+circle(sx,sy,r,sun)
  art+=many(19,()=>{
    const x=Math.round(random()*w), y=Math.round(19+random()*88), length=Math.round(random()*72+22)
    return path(`M${x} ${y}l${length} -2l-13 2l25 1h-${length+12}z`,sun,`opacity="${.085+random()*.4}"`)
  })
  art+=many(37,()=>circle(Math.round(random()*w),Math.round(random()*90),random()*1.3,sun,.55))
  art+=ridge(126,57,far)
  if (kind==='blue') {
    art+=path('M28 169L111 103L127 109L171 72L188 76L213 41L244 80L263 76L373 171Z',hill)
    art+=path('M213 41L215 68L199 81L213 78L178 121L158 119L99 153L158 98L191 75Z',far)
    art+=path('M142 96L171 72L188 76L213 41L249 85L225 70L228 83L212 62L186 97L190 81L159 101L171 83Z M247 81L263 76L304 112L267 90L273 102Z',sun)
    art+=path('M204 131L215 91L225 104L217 81L265 126Z',land)
    art+=path('M0 100L40 129L62 120L145 159L280 151L369 106L400 80V250H0Z',land)
    art+=path('M0 149L117 158L227 151L365 154L400 250H0Z',far)
    art+=many(30,()=>path(`M${random()*317} ${158+random()*40}h${random()*80}v1h-70Z`,sun,'opacity=".4"'))
    art+=tower(302,146,.63,close)+tower(321,144,.94,close)+tower(338,145,.5,close)
  } else if(kind==='grass') {
    art+=path('M0 80L85 120L135 139L203 134L270 110L325 121L400 72V250H0Z',hill)
    art+=tower(240,111,.56,close)+tower(258,112,1.04,close)+tower(279,115,.78,close)+tower(297,115,.5,close)
    art+=path('M224 110L224 93H229V98H233V93H238V99H246V95H291V92H305V126Z',close)
    art+=path('M94 173Q150 139 208 119L236 105L278 110L306 106L400 139V250H0Z',land)
    art+=path('M0 128Q86 112 200 171Q270 162 400 135V250H0Z',bright)
    art+=path('M0 115Q107 147 239 155Q343 122 400 155V250H0Z',hill)
    art+=path('M164 146Q268 147 229 159T236 173Q296 184 210 222H103Q246 188 194 178T208 158Q240 150 164 146',sun)
    art+=path('M0 155L118 164L175 174L38 196L0 198Z M400 125L313 151L239 170L341 162Z',land)
  } else if(kind==='red') {
    art+=path('M0 149L102 81L124 90L161 67L185 71L255 123L278 120L363 148L400 133V250H0Z',hill)
    art+=path('M30 179L120 111L167 45L198 45L249 105L304 144L367 122L400 179V250H0Z',land)
    art+=path('M167 45L181 37L204 45L185 49L209 86L188 71L225 119L183 87L172 60L158 78L162 64L123 105Z',bright)
    art+=path('M153 106L181 58L204 111L178 82L162 113L134 133L115 159L99 158Z',hill)
    art+=path('M177 45Q131 28 150 19Q136 22 131 16Q109 12 91 7L75 0H175Q219 21 189 43Z',ink,'opacity=".38"')
    art+=path('M0 95L68 151L92 155L176 188L286 143L324 143L347 93L375 76L400 91V250H0Z',close)
    art+=path('M40 151L93 154L180 178L281 140L321 137L277 146L199 184L173 207L150 189L98 161Z',bright)
    art+=many(28,()=>circle(random()*w,random()*151+30,random()*1.8,bright,.87))
  } else if(kind==='green'||kind==='moon') {
    art+=ridge(153,76,hill)+forest(150,.71,land)
    art+=path('M0 94L83 89L92 114L141 116L150 108L173 108L177 137L224 141L293 95L400 69V250H0Z',land)
    art+=path('M82 93L109 91L122 158L94 157Z M127 110H148L146 161L128 154Z M220 146L290 92H307L294 141Z',far)
    art+=path('M85 93L92 92L105 151L99 153Z M138 110H143L138 156L135 155Z',sun)
    art+=path('M0 0H55L72 22L59 36L87 42L68 57L100 76L57 80L24 59L64 149L42 171L0 96Z M400 0H338L330 25L288 38L311 59L358 50L325 153H400Z',close)
    art+=path('M0 136Q76 116 159 152T400 112V250H0Z',close)
    art+=path('M58 145Q125 150 185 159L266 127L218 158L314 153L256 169H80Z',hill)
    art+=many(31,()=>circle(random()*w,random()*156+28,random()*2,bright,.93))
  } else {
    art+=ridge(146,56,hill)+ridge(178,62,land)
    art+=pagoda(w*.465,142,.8,close)+pagoda(w*.88,133,.55,close)
    art+=forest(164,.56,close)
    art+=group(w*.679,176,1.05,path('M-46 0L-40 -72H-32L-36 0H-46M36 0L32 -72H40L46 0M-53 -52V-57H53V-52Z M-7 -53V-70H7V-53Z',ink)+path('M-64 -79Q0 -65 64 -79L56 -69Q0 -61 -56 -69Z',ink)+path('M-64 -80Q0 -69 64 -80L62 -77Q0 -64 -62 -77Z',bright))
    art+=path(`M${w} 0H${w-67}l-24 18 -76 5 -24 17 16 5 26 -16 44 1 -26 26 13 2 38 -26 51 -11 29 7Z`,ink)
    art+=many(34,()=>group(random()*w,random()*154+18,.5+random(),path('M-4 0Q-1 -4 4 -2Q2 2 -4 0',sun,'opacity=".8"')))
  }
  if (kind!=='green' && kind!=='red')
    art+=group(event?424:kind==='blue'?161:94,kind==='blue'?53:71,1,`<path d="M-10 -3Q-3 -4 0 1Q4 -5 10 -4 M7 -13Q12 -15 15 -10Q18 -15 22 -14 M-29 1Q-24 0 -22 4Q-20 1 -15 1" fill="none" stroke="${close}" stroke-width="1.7"/>`)
  art+=path(`M0 126L53 165L${w*.41} 203L${w*.62} 195L${w} 130V250H0Z`,ink)
  for(const side of [0,1]) for(let i=0;i<9;i++)
    art+=pine(side?w-i*11:i*11,163+i*4.8,(1.25+random()*.67)*(1-i/10),ink)
  if(event) art+=path('M0 0H400L300 245H0Z',ink,'opacity=".24"')
  art+=`<rect width="100%" height="100%" fill="url(#${id}-fade)"/>`
  return `<svg class="scene" viewBox="0 0 ${w} 242" preserveAspectRatio="xMidYMid slice" aria-hidden="true">${art}</svg>`
}
