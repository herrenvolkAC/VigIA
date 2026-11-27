(function () {
  if (window.__vigiaRadarTechLoaded || location.pathname.startsWith('/radar-tech')) return;
  window.__vigiaRadarTechLoaded = true;

  const style = document.createElement('style');
  style.textContent = `
    #vigia-radar-tech{position:fixed;right:18px;top:14px;z-index:2147483000;display:none;align-items:center;gap:8px;
      min-height:38px;padding:0 13px;border:1px solid #9aa79f;border-radius:20px;background:#fff;color:#173f2d;
      box-shadow:0 4px 18px rgba(15,35,25,.18);font:700 12px/1 Arial,sans-serif;text-decoration:none;letter-spacing:.02em}
    #vigia-radar-tech.radar-inline{position:relative;inset:auto;z-index:auto;min-height:30px;padding:0 10px;box-shadow:none;flex:0 0 auto}
    #vigia-radar-tech:hover{border-color:#176b47;transform:translateY(-1px)}
    #vigia-radar-tech .radar-icon{font-size:17px;line-height:1}
    #vigia-radar-tech .radar-new{display:none;position:absolute;right:-3px;top:-6px;padding:3px 6px;border-radius:9px;
      background:#c92d32;color:#fff;font:700 9px/1 Arial,sans-serif;text-transform:uppercase;letter-spacing:.06em}
    #vigia-radar-tech.is-new .radar-new{display:block}
    @media(max-width:640px){#vigia-radar-tech:not(.radar-inline){right:10px;top:10px}.radar-label{display:none}}
  `;
  document.head.appendChild(style);

  const link = document.createElement('a');
  link.id = 'vigia-radar-tech';
  link.href = '/radar-tech';
  link.setAttribute('aria-label', 'Abrir el ultimo Radar Tech');
  link.innerHTML = '<span class="radar-icon" aria-hidden="true">◉</span><span class="radar-label">Radar Tech</span><span class="radar-new">Nuevo</span>';
  const headerHost = document.querySelector(
    '#vigia-header .header-right, .paper-header .header-right, .page-head .head-actions, header .header-right, .top-actions'
  );
  if (headerHost) {
    link.classList.add('radar-inline');
    headerHost.insertBefore(link, headerHost.firstChild);
  } else {
    document.body.appendChild(link);
  }

  fetch('/api/radar-tech/status', {credentials: 'same-origin'})
    .then(response => response.ok ? response.json() : null)
    .then(data => {
      if (!data || !data.available) return;
      link.style.display = 'flex';
      link.classList.toggle('is-new', Boolean(data.is_new));
      link.title = `${data.is_new ? 'Nuevo informe disponible: ' : 'Ultimo informe: '}${data.name || 'Radar Tech'}`;
    })
    .catch(() => {});
})();
