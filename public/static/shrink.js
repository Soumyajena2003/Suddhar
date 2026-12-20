/* Shrinks photos in the browser before upload: smaller upload, faster reading, fits host size limits. */
(function () {
  var MAX_TOTAL = 4000000;

  function shrink(file) {
    if (!/^image\/(png|jpeg|webp)$/.test(file.type)) return Promise.resolve(file);
    return createImageBitmap(file).then(function (bmp) {
      var scale = Math.min(1, 1800 / Math.max(bmp.width, bmp.height));
      var c = document.createElement('canvas');
      c.width = Math.round(bmp.width * scale); c.height = Math.round(bmp.height * scale);
      c.getContext('2d').drawImage(bmp, 0, 0, c.width, c.height);
      return new Promise(function (res) {
        c.toBlob(function (b) {
          if (!b || b.size >= file.size) return res(file);
          res(new File([b], file.name.replace(/\.\w+$/, '') + '.jpg', { type: 'image/jpeg' }));
        }, 'image/jpeg', 0.85);
      });
    }).catch(function () { return file; });
  }

  /* o: { form, input, errBox, btn, idleText, wait (optional element), tooBig (message prefix) } */
  window.attachShrink = function (o) {
    var busy = false;
    function showErr(msg) { o.errBox.textContent = msg; o.errBox.hidden = false; window.scrollTo(0, 0); }
    o.form.addEventListener('submit', function (e) {
      if (busy) { e.preventDefault(); return; }
      if (!o.input.files.length || !window.createImageBitmap || !window.DataTransfer) return; // plain upload
      e.preventDefault();
      o.errBox.hidden = true; busy = true; o.btn.disabled = true; o.btn.textContent = 'Preparing…';
      Promise.all(Array.prototype.map.call(o.input.files, shrink)).then(function (files) {
        var total = files.reduce(function (s, f) { return s + f.size; }, 0);
        if (total > MAX_TOTAL) {
          busy = false; o.btn.disabled = false; o.btn.textContent = o.idleText;
          return showErr('Your files are too large (' + (total / 1e6).toFixed(1) + ' MB, limit 4 MB). ' + o.tooBig);
        }
        var dt = new DataTransfer();
        files.forEach(function (f) { dt.items.add(f); });
        o.input.files = dt.files;
        o.btn.textContent = 'Analysing…';
        if (o.wait) o.wait.hidden = false;
        o.form.submit();
      });
    });
  };
})();
