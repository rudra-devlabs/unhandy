/* Unhandy. One small texture, bounded compositor animations, no render loop. */
window.UnhandyCursor = function (host, source = 'art/chrome-64.png', spinSource = '', textSource = 'art/text-64.png') {
  const timings = {move:300, click:320, double:410, hold:410, scroll:360,
    grab:300, drop:350, scan:430, type:420, success:410, error:360, spin:1024,
    thinking:1000, verifying:1000};
  const low = matchMedia('(prefers-reduced-motion: reduce)');
  const wrap = document.createElement('div');
  wrap.style.cssText = 'position:absolute;inset:0;pointer-events:none;opacity:0;overflow:visible';
  wrap.setAttribute('aria-hidden','true');
  host.appendChild(wrap);
  function part(tag,css) {
    const el = document.createElement(tag);
    el.style.cssText='position:absolute;box-sizing:border-box;display:block;opacity:0;'+css;
    wrap.appendChild(el); return el;
  }
  const ring = 'inset:21%;border:2px solid #fafafa;outline:1px solid #151515aa;border-radius:50%;';
  const outer = part('div',ring), inner = part('div',ring+'border-color:#bcbcbc;');
  // Match the native cursor's 16,2 hotspot at 32px.
  const css = 'width:32%;height:32%;left:34%;top:48%;transform-origin:50% 6.25%;';
  const echoes = [part('img',css),part('img',css)], tip = part('img',css);
  for(const img of [...echoes,tip])img.src=source;
  const mark = part('div','left:30%;top:30%;width:40%;height:40%;');
  const spin = part('img','inset:25%;width:50%;height:50%;');
  const beam = part('img','width:32%;height:32%;left:34%;top:34%;');
  beam.src=textSource;
  const badge = part('div','width:14%;height:14%;left:54%;top:47%;');
  const glyphs = {
    thinking:'<g><circle cx="30" cy="20" r="4.5" fill="#fff"/><circle cx="15" cy="11.34" r="3.5" fill="#ddd"/><circle cx="15" cy="28.66" r="3" fill="#aaa"/></g>',
    verifying:'<path d="M9 16V9H16 M24 9H31V16 M31 24V31H24 M16 31H9V24" stroke="#ddd" fill="none" stroke-width="2.6"/><rect x="8" y="18" width="24" height="4" rx="2" fill="#fff"/>'
  };
  const anim = (el,frames,duration,delay=0) => el.animate(frames,{duration,delay,fill:'both',easing:'cubic-bezier(.2,.78,.32,1)'});
  function clear() {
    for(const a of wrap.getAnimations({subtree:true}))a.cancel();
    wrap.style.opacity=tip.style.opacity=badge.style.opacity=beam.style.opacity='0';
    if(spin.hasAttribute('src'))spin.removeAttribute('src');
  }
  function play(name='click', persistent=false) {
    clear();
    if(!Object.hasOwn(timings,name))name='click';
    const ms=timings[name];
    if(name==='move' && persistent){
      wrap.style.opacity=tip.style.opacity='1';
      return;
    }
    if(Object.hasOwn(glyphs,name)){
      const thinking=name==='thinking';
      wrap.style.opacity=tip.style.opacity=badge.style.opacity='1';
      badge.innerHTML='<svg viewBox="0 0 40 40" style="display:block;width:100%;height:100%"><circle cx="20" cy="20" r="19" fill="#121216" stroke="#f7f5ef" stroke-width="2"/>'+glyphs[name]+'</svg>';
      const target=badge.querySelector(thinking?'g':'rect');
      target.style.transformOrigin='center';
      const poses=thinking?['rotate(0deg)','rotate(360deg)']:['translateY(-19%)','translateY(19%)','translateY(-19%)'];
      if(!low.matches)target.animate({transform:poses},{iterations:persistent?Infinity:1,duration:ms,easing:thinking?'linear':'ease-in-out'});
      if(!persistent){
        const clock=wrap.animate([{opacity:1},{opacity:1}],ms);
        clock.onfinish=()=>{if(clock.playState==='finished')clear()};
      }
      return;
    }
    if(name==='type' && persistent){
      wrap.style.opacity=beam.style.opacity='1';
      if(!low.matches)beam.animate({opacity:[1,.42,1]},{duration:860,iterations:Infinity});
      return;
    }
    const fade = wrap.animate([{opacity:1},{opacity:1,offset:.67},{opacity:0}],{duration:low.matches?175:ms});
    fade.onfinish=()=>{if(!wrap.getAnimations().some(a=>a.playState==='running'))clear()};
    if(low.matches){anim(name==='type'?beam:tip,[{opacity:1},{opacity:1}],175);return;}
    const ping=(el=outer,delay=0,d=ms)=>anim(el,[{transform:'scale(.18)',opacity:.98},{transform:'scale(1.35)',opacity:0}],d,delay);
    const motion=(...poses)=>anim(tip,poses.map(transform=>({transform,opacity:1})),ms*.82);
    const rest='translate(0,0) scale(1) rotate(0deg)',press='scale(.76)';
    switch(name){
      case 'move':tip.style.opacity='1';break;
      case 'double':ping(outer,0,270);ping(inner,117,290);motion(press,rest,press,rest);break;
      case 'hold':anim(outer,[{opacity:.9,transform:'scale(1.18)'},{opacity:.9,transform:'scale(.42)'}],310);motion(rest,press,press,rest);break;
      case 'grab':motion(rest,'scale(.78) rotate(-14deg)','scale(.88) rotate(-9deg)');
        anim(inner,[{opacity:.1,transform:'scale(1)'},{opacity:1,transform:'scale(.35)'}],215);break;
      case 'drop':motion('translateY(-37%) scale(.91)',press,rest);ping(outer,75,275);break;
      case 'scroll':motion(rest,'translateY(17%)',rest,'translateY(17%)',rest);
        echoes.forEach((el,i)=>anim(el,[{opacity:.35,transform:'translateY(0)'},{opacity:0,transform:'translateY(60%)'}],195,i*95));break;
      case 'type':anim(beam,[{opacity:1,transform:'scaleY(.74)'},{opacity:1,transform:'scaleY(1.08)'},{opacity:.55,transform:'scaleY(1)'},{opacity:1,transform:'scaleY(1)'}],ms);break;
      case 'scan':
        mark.innerHTML='<svg viewBox="0 0 40 40" fill="none" stroke="#fff" stroke-width="2.5"><path d="M1 11V1H11 M29 1H39V11 M39 29V39H29 M11 39H1V29"/></svg>';
        anim(mark,[{opacity:.5,transform:'scale(1.75)'},{opacity:1,transform:'scale(.82)'}],315);motion('scale(.8)',rest);break;
      case 'success':case 'error':
        mark.innerHTML='<svg viewBox="0 0 40 40"><circle cx="20" cy="20" r="19" stroke="#fff" fill="'+(name==='success'?'#191919':'#ce3232')+'"/><path fill="none" stroke="#fff" stroke-width="4" stroke-linecap="round" stroke-linejoin="round" d="'+(name==='success'?'M10 21L17 28L30 13':'M12 12L28 28 M28 12L12 28')+'"/></svg>';
        anim(mark,[{opacity:0,transform:'scale(.25)'},{opacity:1,transform:'scale(1.08)'},{opacity:1,transform:'scale(1)'}],225);
        if(name==='success')ping();else anim(mark,[{translate:'-12%'},{translate:'12%'},{translate:'-6%'},{translate:'0%'}],205);
        break;
      case 'spin':if(spinSource){spin.src=spinSource;anim(spin,[{opacity:1},{opacity:1}],ms);}else motion('rotate(-30deg)',rest);break;
      default:ping();motion(rest,press,'scale(1.055)',rest);
    }
  }
  return {play,clear,destroy(){clear();wrap.remove()},timings};
};
