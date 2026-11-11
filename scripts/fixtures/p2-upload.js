/* Local-only receipt for the selected file. Never submits data to a server. */
(function () {
  function receipt(name, text, runId) {
    return 'P2_UPLOAD_OK|' + JSON.stringify({name: name, text: text, run_id: runId || ''});
  }
  if (typeof module !== 'undefined') module.exports = {receipt};
  if (typeof document === 'undefined') return;
  const input = document.getElementById('p2-file');
  const output = document.getElementById('p2-upload-result');
  let version = 0;
  input.addEventListener('change', async function () {
    const current = ++version;
    output.textContent = 'P2_UPLOAD_READING';
    const files = input.files;
    if (!files || files.length !== 1) {output.textContent = 'P2_UPLOAD_ERROR|select_one_file'; return;}
    const file = files[0];
    if (!file.name.toLowerCase().endsWith('.txt') || file.size > 4096) {
      output.textContent = 'P2_UPLOAD_ERROR|txt_at_most_4096_bytes'; return;
    }
    try {
      const bytes = await file.arrayBuffer();
      if (current !== version) return;
      const text = new TextDecoder('utf-8', {fatal: true}).decode(bytes);
      const runId = new URLSearchParams(location.hash.slice(1)).get('p2run') || '';
      output.textContent = receipt(file.name, text, runId);
    } catch (error) {
      if (current === version) output.textContent = 'P2_UPLOAD_ERROR|read_or_utf8_failed';
    }
  });
}());
