'use strict'
const icons = {
  home:'M3 10L12 3L21 10V20H15V14H9V20H3Z',
  grid:'M3 3H10V10H3ZM14 3H21V10H14ZM3 14H10V21H3ZM14 14H21V21H14Z',
  play:'M7 4L20 12L7 20Z',
  run:'M2 19L9 5L13 13L16 9L22 19ZM8 19L11.5 11M9 5V2H15L13 4L15 6H10',
  swords:'M4 3L7 4L19 16L16 19L4 7ZM4 20L10 14M7 13L11 17M14 9L19 4L21 3L20 7L16 11M14 19L19 14M17.5 17.5L21 21',
  cards:'M9 19L6 20L2 6L9 4M9 3H20V19H9ZM12 11L14.5 7.5L17 11L14.5 14.5Z',
  time:'M3 6V11H8M3.5 10A9 9 0 1 1 4 16M12 7V12L16 14',
  clock:'M21 12A9 9 0 1 1 3 12A9 9 0 1 1 21 12M12 7V12L15 14',
  phone:'M8 2H16Q19 2 19 5V19Q19 22 16 22H8Q5 22 5 19V5Q5 2 8 2M10 18H14',
  users:'M3 20V18Q3 14 9 14T15 18V20M13 7A4 4 0 1 1 5 7A4 4 0 1 1 13 7M16 4Q21 7 16 10M18 14Q22 15 21 20',
  book:'M5 4H19V21H5ZM9 2V6M15 2V6M9 10H15M9 14H15M9 18H12',
  world:'M3 12A9 9 0 1 0 21 12A9 9 0 1 0 3 12M3 12H21M12 3Q4 12 12 21Q20 12 12 3',
  more:'M7 10L12 15L17 10', next:'M9 5L16 12L9 19', switch:'M7 9L12 4L17 9M7 15L12 20L17 15',
  refresh:'M20 4V10H14M4 20V14H10M20 10A8 8 0 0 0 5 8M4 14A8 8 0 0 0 19 16',
  menu:'M3 6H21M3 12H21M3 18H21', close:'M5 5L19 19M19 5L5 19',
  back:'M19 12H4M10 6L4 12L10 18', arrow:'M4 12H20M13 5L20 12L13 19',
  settings:'M3 6H9M14 6H21M10 4H14V8H10ZM3 17H13M17 17H21M13 15H17V19H13Z',
  sp:'M12 2Q13 10 21 12Q13 14 12 22Q11 14 3 12Q11 10 12 2M19 2V6M17 4H21',
  energy:'M14 2L4 14H11L10 22L20 10H13Z', plus:'M4 12H20M12 4V20', minus:'M4 12H20',
  check:'M4 12L9 17L20 6', lock:'M5 11H19V21H5ZM8 11V7A4 4 0 1 1 16 7V11M12 15V17',
  upload:'M12 16V3M6 9L12 3L18 9M3 16V21H21V16',
  edit:'M4 16L16 4L20 8L8 20H4ZM13 7L17 11', stop:'M5 5H19V19H5Z',
  logout:'M9 4H4V20H9M14 7L20 12L14 17M8 12H20',
  copy:'M9 9H21V21H9ZM5 15H3V3H15V5', save:'M4 3H16L20 7V21H4ZM8 3V10H15V3M8 21V14H16V21',
  info:'M21 12A9 9 0 1 1 3 12A9 9 0 1 1 21 12M12 16V11M12 8V7.9',
  bag:'M5 8H19L21 21H3ZM8 10V7A4 4 0 1 1 16 7V10',
  key:'M15 12A5 5 0 1 0 10 7Q10 8 10.5 9L3 16V21H7V18H10V15L13 12ZM16 7H16.1',
  wallet:'M4 7H20V20H4A2 2 0 0 1 2 18V7Q2 5 4 5L17 3V7M21 11H15V16H21Z',
  eye:'M2 12Q12 -2 22 12Q12 26 2 12M15 12A3 3 0 1 1 9 12A3 3 0 1 1 15 12',
  heart:'M12 20L3 11Q0 4 7 4Q10 4 12 7Q14 4 17 4Q24 4 21 11Z',
  shield:'M12 2L20 5V12Q19 18 12 22Q5 18 4 12V5ZM8 12L11 15L16 9',
  link:'M9 14L15 8M11 6L13 4Q17 0 21 5Q23 8 19 12L17 14M7 10L4 13Q0 18 5 21Q8 23 12 19L14 17',
  flag:'M5 22V3Q9 1 13 4T21 4V15Q16 17 12 14T5 14'
}
function ico(id,size=18){
  return `<svg class="icon" aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.85"><path d="${icons[id]||icons.info}"/></svg>`
}
const treasures={
  stp:'<path fill="#177b72" d="M18 1L4 18L11 22L9 31L27 13L21 10Z"/><path fill="#86ffcd" d="M18 1L4 18H13L9 31L25 12H16Z"/><path fill="#27dba1" d="M4 18L16 12H25L13 18L9 31L25 12H16L18 1Z"/>',
  stones:'<path d="M2 12L8 4H24L30 12L16 29Z" fill="#9154eb"/><path d="M8 4H24L20 12H11Z" fill="#d8c3ff"/><path d="M2 12H30L24 4L20 12L16 29L11 12L8 4Z" fill="#bd87ff"/><path d="M11 12L16 4L20 12Z" fill="#efe6ff"/><path d="M2 12L16 29L11 12Z" fill="#7650de"/><path d="M20 12L30 12L24 4Z" fill="#ddadff"/>',
  gold:'<ellipse cx="16" cy="17" rx="13" ry="13" fill="#bf6b26"/><circle cx="16" cy="14" r="12" fill="#ffdc69"/><circle cx="16" cy="14" r="9" fill="#eda231"/><path d="M16 6L21 14L16 22L11 14Z" fill="#ffeb89"/><path d="M6 6L9 7L7 9Z" fill="white"/>',
  power:'<path d="M4 2L12 5L27 22L23 26L7 10Z" fill="#739cf7"/><path d="M4 2L10 5L24 19L22 21Z" fill="#dcf1ff"/><path d="M28 2L20 5L5 22L9 26L25 10Z" fill="#98c3ff"/><path d="M28 2L22 5L8 19L10 21Z" fill="#e1f0ff"/><path d="M4 17L14 27M18 27L28 17" stroke-width="3" stroke-linecap="round" stroke="#5899ff"/><path d="M9 22L3 28M23 22L29 28" stroke-width="3" stroke-linecap="round" stroke="#a8d4ff"/>'
}
function gem(key){
  return `<svg aria-hidden="true" class="gem" viewBox="0 0 32 32">${treasures[key]}</svg>`
}

function skyline(){
  const many=(n,fn)=>Array.from({length:n},(_,i)=>fn(i)).join('')
  let seed=14791
  const random=()=>((seed=seed*48271%2147483647)/2147483647)
  const tower=(x,y,s)=>`<g transform="translate(${x} ${y}) scale(${s})">
    <path d="M-12 0L-10 -30H-13V-37H13V-30H10L12 0Z" fill="#123144"/>
    <path d="M-15 -37L0 -62L15 -37H9L4 -40L4 -37Z" fill="#17384a"/>
    <path d="M0 -62V-74L23 -67L0 -66" fill="#82e1ce"/>
    <path d="M-4 -21V-26Q-2 -31 0 -26V-21ZM4 -14V-18H6V-14Z" fill="#ffde93"/>
  </g>`
  const pines=(x,y,n,c)=>many(n,i=>{
    const a=x+i*12,b=y+Math.sin(i/4)*9,h=20+random()*45
    return `<path d="M${a} ${b}l-9 0 5 -15 -4 2 5 -15 -3 1 6 -${h} 6 ${h} -3 -1 5 15 -4 -2 5 15Z" fill="${c}"/>`
  })
  return `<svg class="scene" aria-hidden="true" viewBox="0 0 780 240" preserveAspectRatio="xMaxYMid slice">
    <defs>
      <linearGradient id="horizon" x2="0" y2="1"><stop stop-color="#172d4a"/><stop offset=".35" stop-color="#326477"/><stop offset=".68" stop-color="#81d4c1"/><stop offset="1" stop-color="#225e69"/></linearGradient>
      <radialGradient id="halo"><stop stop-color="#a4fae3" stop-opacity=".52"/><stop offset="1" stop-color="#a4fae3" stop-opacity="0"/></radialGradient>
      <linearGradient id="lagoon" x2="0" y2="1"><stop stop-color="#65adac"/><stop offset="1" stop-color="#133247"/></linearGradient>
    </defs>
    <rect width="780" height="240" fill="url(#horizon)"/>
    <circle cx="548" cy="80" r="153" fill="url(#halo)"/>
    ${many(84,()=>`<circle cx="${~~(random()*780)}" cy="${~~(random()*109)}" r="${(.24+random()*.94).toFixed(1)}" fill="#b3faea" opacity=".75"/>`)}
    <circle cx="548" cy="80" r="43" fill="#e5ffde"/>
    <path d="M283 72L390 68L371 65L412 67L433 71L410 73ZM453 86L509 82L550 86ZM585 59L664 54L681 58L721 60ZM658 97L742 95L780 100Z" fill="#daf7df" opacity=".28"/>
    <path d="M0 152L131 103L186 120L253 78L327 107L399 62L459 119L495 95L546 138L659 105L693 65L780 122V189H0Z" fill="#3b7884"/>
    <path d="M327 107L399 62L433 94L403 80L402 86L395 73L373 90L382 78ZM658 106L693 65L729 96L700 82L694 85L693 73Z" fill="#8ac8bd"/>
    <path d="M0 124L215 110L330 148L393 102L451 134L474 113L563 159L713 107L780 96V181H0Z" fill="#245569"/>
    <path d="M0 169L207 127L333 167L377 138L458 160L502 151L542 173L657 126L780 130V195H0Z" fill="#1c465c"/>
    <rect y="174" width="780" height="66" fill="url(#lagoon)"/>
    ${many(29,i=>`<path d="M${~~(485+random()*78)} ${175+i*1.9}h${~~(12+random()*58)}l-17 1.6Z" fill="#c6fbdc" opacity="${(.48-i*.014).toFixed(2)}"/>`)}
    <path d="M561 149V118H580V106H620V97H641V148Z" fill="#1e4757"/>
    ${tower(575,137,.78)}${tower(607,132,1.24)}${tower(635,133,.91)}${tower(656,137,.52)}
    <path d="M524 172L540 162L546 143L561 139V126L567 122H629L649 135L663 132L689 146L736 156L780 161V174H524Z" fill="#102e42"/>
    <path d="M560 148L566 141L603 143L632 152L615 150L580 145Z" fill="#3c6970"/>
    <path d="M780 107L729 137L664 159L618 172L701 185L634 191L780 224Z" fill="#163449"/>
    ${pines(691,176,10,'#143346')}
    <path d="M0 94L206 129L306 147L423 184L464 191L322 204L442 211L498 227L585 229L660 204L780 180V240H0Z" fill="#102b40"/>
    ${pines(243,186,12,'#122e42')}${pines(718,218,8,'#0b2136')}
    <path d="M0 173L268 172L362 191L435 214L601 240H0ZM607 240L690 210L780 186V240Z" fill="#0d2237"/>
    <path d="M452 69q6 -1 9 3q4 -5 10 -4 M468 59q5 -1 7 2q3 -4 9 -3 M437 52q5 0 7 4q5 -5 9 -4" stroke="#213e51" stroke-width="1.8" fill="none"/>
  </svg>`
}
