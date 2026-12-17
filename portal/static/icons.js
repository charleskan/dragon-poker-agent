'use strict'
const icons = {
  shut:'M2 12Q12 2 22 12Q12 22 2 12ZM3 3L21 21',
  star:'M12 2L14.9 8.1L21.5 8.9L16.6 13.6L17.9 20.5L12 17L6 20.5L7.3 13.6L2.5 8.9L9.2 8.1Z',
  user:'M5 21V17C5 11 19 11 19 17V21M8 7a4 4 0 1 0 8 0a4 4 0 1 0 -8 0',
  crown:'M3 6L8 11L12 4L16 11L21 6L19 18H5ZM7 21H17',
  dots:'M5 12h.1M12 12h.1M19 12h.1',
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
  return `<svg class="icon" aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="2.1"><path d="${icons[id]||icons.info}"/></svg>`
}
const treasures={
  cards:'<rect x="4" y="6" width="18" height="23" rx="3" fill="#367adc" transform="rotate(-13 13 17)"/><rect x="10" y="3" width="19" height="25" rx="3" fill="#228bbe"/><rect x="10" y="2" width="19" height="23" rx="3" fill="#71e7ff"/><rect x="12" y="4" width="15" height="19" rx="2" fill="#e3fbff"/><path d="M19.5 6L25 13.5L19.5 21L14 13.5Z" fill="#198bd8"/><path d="M19.5 6L25 13.5H14Z" fill="#4bd9fd"/>',
  stp:'<path fill="#177b72" d="M18 1L4 18L11 22L9 31L27 13L21 10Z"/><path fill="#86ffcd" d="M18 1L4 18H13L9 31L25 12H16Z"/><path fill="#27dba1" d="M4 18L16 12H25L13 18L9 31L25 12H16L18 1Z"/>',
  stones:'<path d="M2 12L8 4H24L30 12L16 29Z" fill="#9154eb"/><path d="M8 4H24L20 12H11Z" fill="#d8c3ff"/><path d="M2 12H30L24 4L20 12L16 29L11 12L8 4Z" fill="#bd87ff"/><path d="M11 12L16 4L20 12Z" fill="#efe6ff"/><path d="M2 12L16 29L11 12Z" fill="#7650de"/><path d="M20 12L30 12L24 4Z" fill="#ddadff"/>',
  gold:'<ellipse cx="16" cy="17" rx="13" ry="13" fill="#bf6b26"/><circle cx="16" cy="14" r="12" fill="#ffdc69"/><circle cx="16" cy="14" r="9" fill="#eda231"/><path d="M16 6L21 14L16 22L11 14Z" fill="#ffeb89"/><path d="M6 6L9 7L7 9Z" fill="white"/>',
  power:'<path d="M4 2L12 5L27 22L23 26L7 10Z" fill="#739cf7"/><path d="M4 2L10 5L24 19L22 21Z" fill="#dcf1ff"/><path d="M28 2L20 5L5 22L9 26L25 10Z" fill="#98c3ff"/><path d="M28 2L22 5L8 19L10 21Z" fill="#e1f0ff"/><path d="M4 17L14 27M18 27L28 17" stroke-width="3" stroke-linecap="round" stroke="#5899ff"/><path d="M9 22L3 28M23 22L29 28" stroke-width="3" stroke-linecap="round" stroke="#a8d4ff"/>'
}
function gem(key){
  return `<svg aria-hidden="true" class="gem" viewBox="0 0 32 32">${treasures[key]}</svg>`
}


// Small original emblems share one 56-unit grid so stage rows stay legible at 40 px.
const questArt={
  grass:'<circle fill="#fff357" cx="37" cy="16" r="8"/><path fill="#9aff91" d="M-4 41L16 14L31 33L43 21L64 46L58 60H-4Z"/><path fill="#fff" d="M10 22L16 14L23 23L19 22L17 25L15 21Z" stroke-width="1.5"/><path d="M-3 43Q18 29 63 39V60H-3Z" fill="#51e983"/><path d="M-2 49Q29 43 58 28V60H-2Z" fill="#cbff36"/><path d="M17 42V27M10 34L16 39L23 32" stroke-width="2.5"/>',
  red:'<path d="M4 48L9 29L16 34L25 8L38 17L45 39L51 27L54 50Z" fill="#ff4472" stroke="none"/><path d="M26 4Q45 17 40 27L46 22Q51 49 29 50C8 50 6 32 14 20Q16 27 19 27Q28 22 26 4Z" fill="#ff6126"/><path d="M25 49Q16 38 28 26L30 34L34 30Q42 44 30 49Z" fill="#fff851" stroke-width="2"/><path d="M9 11l3 5M42 7L39 12" stroke="#fff" stroke-width="3"/>',
  green:'<path d="M45 8Q42 40 23 41Q6 43 12 26Q15 19 27 18Q40 16 45 8Z" fill="#60e761"/><path d="M10 47L32 23M26 30L36 30M19 37L19 28"/><path d="M5 17Q14 19 16 11Q8 7 5 17ZM44 34Q36 41 42 47Q51 45 44 34Z" fill="#d0ff71"/>',
  blue:'<path d="M27 6C19 22 10 26 10 34C10 56 45 56 45 34Q45 26 27 6Z" fill="#3dc8ff"/><path d="M16 32Q14 40 23 43" stroke="white" stroke-width="4"/><path d="M31 23L37 32M48 8L43 18M8 11L13 19" stroke="#fff"/><path d="M34 31L40 34L34 41L31 35Z" fill="#ffff7b" stroke-width="1.5"/>',
  event:'<path d="M7 21L19 17L27 5L34 17L48 20L39 32L41 46L28 39L13 46L16 32Z" fill="#ffeb49"/><path d="M26 24L33 26L27 33L23 29Z" fill="white" stroke-width="1.6"/>'
}
function emblem(q){
  const kind=Object.hasOwn(questArt,q?.id)?q.id:'event'
  return `<svg aria-hidden="true" class="emblem ${kind}" viewBox="0 0 56 56" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" fill="none">${questArt[kind]}</svg>`
}
