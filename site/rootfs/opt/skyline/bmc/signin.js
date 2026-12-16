// The BMC's native form sends only a marker to the bridge. The actual
// credential is available only on the controller, after device verification.
(function () {
  'use strict';
  const user = USERNAME_JSON;
  document.addEventListener('DOMContentLoaded', () => {
    const panel = document.createElement('div');
    panel.style.cssText = 'position:fixed;inset:0;z-index:2147483647;display:grid;place-content:center;background:#f4f6fb;color:#213351;text-align:center;font:16px/1.8 sans-serif';
    panel.setAttribute('role','status');
    panel.textContent = '正在登录带外控制台…';
    document.body.appendChild(panel);
    let submitted=false;
    const start = Date.now();
    const timer=setInterval(() => {
      if (location.hash.includes('dashboard') || (submitted && sessionStorage.getItem('garc'))) {
        panel.remove();
        clearInterval(timer);
        return;
      }
      if (Date.now()-start>30000) {
        clearInterval(timer);
        panel.textContent='带外登录未完成，请关闭此页，在 Skyline 核实设备状态及带外账号。';
        return;
      }
      const account=document.getElementById('userid');
      const password=document.getElementById('password');
      const login=document.getElementById('btn-login');
      if (submitted || !account || !password || !login || login.disabled) return;
      submitted=true;
      const remember=document.getElementById('remember_me');
      if (remember) remember.checked=false;
      account.value=user;
      password.setAttribute('autocomplete','off');
      password.value='SkylineLogin';
      login.click();
      password.value='';
    },200);
  }, {once:true});
}());
