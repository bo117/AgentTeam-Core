/* ==========================================================================
   00-head.js — <script> 开头
   取自原 app.js 第 1-1 行（连续区间，顺序未改）
 ========================================================================== */
<script>
/* 白底硬锁 —— 控制台是浅色工作台，不接受运行环境把深色主题注进来。
   >> 为什么需要它 <<
   出现过「白色界面又变黑」：文件里没有深色标记（body 无 data-ds-dark-theme），
   截图采样也确实是白的，但实际运行时某个宿主/扩展/强制深色会在 body 上补这个属性，
   而深色令牌全都挂在这个属性下（body[data-ds-dark-theme]）。
   这里在最早时机清一次，并盯着后续注入。只删这一个属性，不改系统配色偏好，
   也不碰组件自身样式；将来真做主题切换时，把这段换成一个开关即可。 */
(function () {
  var html = document.documentElement;
  html.style.colorScheme = 'light';
  function lockLight() {
    if (document.body && document.body.hasAttribute('data-ds-dark-theme')) {
      document.body.removeAttribute('data-ds-dark-theme');
    }
    if (html.hasAttribute('data-ds-dark-theme')) {
      html.removeAttribute('data-ds-dark-theme');
    }
  }
  lockLight();
  document.addEventListener('DOMContentLoaded', lockLight);
  try {
    new MutationObserver(lockLight).observe(html, {
      attributes: true, subtree: true, attributeFilter: ['data-ds-dark-theme']
    });
  } catch (e) { /* 老浏览器没有 MutationObserver 就只清一次 */ }
})();
