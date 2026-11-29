(function(){
  'use strict';
  var layout=document.querySelector('#videos .video-layout');
  var menu=layout&&layout.querySelector('.video-menu');
  if(!menu||document.getElementById('discovery-video-select'))return;
  var buttons=Array.from(menu.querySelectorAll('button[data-video]'));
  if(!buttons.length)return;
  var bar=document.createElement('div');bar.className='discovery-video-controls';
  var field=document.createElement('div');field.className='discovery-video-field';
  var label=document.createElement('label');label.htmlFor='discovery-video-select';label.textContent='Choisir une vidéo';
  var select=document.createElement('select');select.id='discovery-video-select';
  buttons.forEach(function(button,index){
    var content=button.querySelector('div');
    var title=content?Array.from(content.childNodes).filter(function(n){return n.nodeType===3}).map(function(n){return n.textContent.trim()}).filter(Boolean).join(' '):button.textContent.trim();
    var duration=button.querySelector('small');
    var option=document.createElement('option');option.value=button.dataset.video;
    option.textContent=(index+1)+'. '+title+(duration?' — '+duration.textContent.trim():'');select.append(option);
  });
  field.append(label,select);
  var cta=document.createElement('a');cta.className='discovery-signup-cta';cta.href='/decouverte/commencer';cta.textContent='Créer mon accès gratuit';
  bar.append(field,cta);layout.insertBefore(bar,menu);
  function sync(){var active=buttons.find(function(button){return button.getAttribute('aria-current')==='step'});if(active)select.value=active.dataset.video;}
  select.addEventListener('change',function(){var button=buttons.find(function(b){return b.dataset.video===select.value});if(button)button.click();sync();});
  new MutationObserver(sync).observe(menu,{subtree:true,attributes:true,attributeFilter:['aria-current']});
  sync();document.body.classList.add('discovery-video-menu-ready');
})();
