/* Device classification, loaded synchronously before first paint so the
   phone layout never flashes a desktop-width page. Extracted from an inline
   <script> so the Content-Security-Policy can forbid inline scripts outright.
   It must stay a blocking (non-defer) script: deferring it would let the
   desktop shell paint first on a phone. */
(function () {
  var coarse = false;
  try {
    coarse = window.matchMedia('(pointer: coarse)').matches ||
             window.matchMedia('(hover: none)').matches;
  } catch (e) {
    coarse = ('ontouchstart' in window) || navigator.maxTouchPoints > 0;
  }
  /* The shell follows the WIDTH, not the pointer.
     It used to be `coarse && !wide`, while the resize handler below has always
     been width-only. The two disagreed: a 390 px window loaded fresh got
     device-pc, the same window reached by shrinking got device-phone. The
     device-pc branch then missed every phone rule - the Node telemetry table
     had no scroll box and pushed the document to 608 px wide, and the sidebar
     strip clipped its own 53 px of content into a 44 px bar.
     Pointer type still matters, but only for `data-input` (hover and tap
     affordances), never for layout. */
  var phone = window.innerWidth <= 920;
  document.documentElement.classList.add(phone ? 'device-phone' : 'device-pc');
  document.documentElement.dataset.input = coarse ? 'touch' : 'pointer';
  window.__labIsPhone = function () { return window.innerWidth <= 920; };
  /* Rotating a phone or dragging a desktop window across the 920 px line must
     re-classify, otherwise the page keeps a layout that no longer matches the
     viewport it is in. */
  var last = phone;
  window.addEventListener('resize', function () {
    var now = window.innerWidth <= 920;
    if (now === last) return;
    last = now;
    var root = document.documentElement;
    root.classList.toggle('device-phone', now);
    root.classList.toggle('device-pc', !now);
  }, { passive: true });
})();
