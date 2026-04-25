from flask import Flask, request, jsonify, send_file, after_this_request
from flask_cors import CORS
from PIL import Image
import zipfile
import io
import os
import uuid
import tempfile
import threading
import time

app = Flask(__name__)
CORS(app)

# Temp storage for generated ZIPs (cleaned up after download)
temp_zips = {}

def cleanup_after_delay(key, delay=300):
    """Delete temp ZIP from memory after delay seconds"""
    def _cleanup():
        time.sleep(delay)
        temp_zips.pop(key, None)
    threading.Thread(target=_cleanup, daemon=True).start()


def natural_sort_key(filename):
    import re
    parts = re.split(r'(\d+)', filename)
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def compress_images_to_zip(files, max_size_mb=18):
    """
    Binary search over JPEG quality to keep ZIP under max_size_mb.
    Returns (zip_bytes, quality_used, size_mb, over_limit)
    """
    max_bytes = max_size_mb * 1024 * 1024

    def build_entries(quality):
        entries = []
        for i, f in enumerate(files):
            img = Image.open(f.stream).convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            pad = max(2, len(str(len(files))))
            entries.append((f"{str(i+1).zfill(pad)}.jpg", buf.getvalue()))
            f.stream.seek(0)  # reset for possible reuse
        return entries

    def make_zip(entries):
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for name, data in entries:
                zf.writestr(name, data)
        return zbuf.getvalue()

    def est_size(entries):
        return sum(len(data) for _, data in entries)

    # Try initial quality 85
    init_quality = 85
    entries = build_entries(init_quality)
    if est_size(entries) <= max_bytes:
        return make_zip(entries), init_quality, est_size(entries) / 1024 / 1024, False

    # Binary search
    lo, hi = 10, init_quality - 1
    best_entries, best_quality = None, None
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = build_entries(mid)
        if est_size(cand) <= max_bytes:
            best_entries, best_quality = cand, mid
            lo = mid + 1
        else:
            hi = mid - 1

    if best_entries:
        return make_zip(best_entries), best_quality, est_size(best_entries) / 1024 / 1024, False

    # Fallback q=10
    fallback = build_entries(10)
    return make_zip(fallback), 10, est_size(fallback) / 1024 / 1024, True


@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'})


@app.route('/process', methods=['POST'])
def process():
    """
    Accepts multipart form data:
      - files[]: image files
      - folders[]: folder name for each file (same index)
      - max_size: max ZIP size in MB (default 18)
    Returns JSON list of { folder, key, size_mb, quality, warn }
    """
    try:
        max_size = float(request.form.get('max_size', 18))
        folder_names = request.form.getlist('folders[]')
        files = request.files.getlist('files[]')

        if not files:
            return jsonify({'error': 'No files uploaded'}), 400

        # Group files by folder
        folder_map = {}
        for i, f in enumerate(files):
            fname = folder_names[i] if i < len(folder_names) else 'folder'
            if fname not in folder_map:
                folder_map[fname] = []
            folder_map[fname].append(f)

        results = []
        for folder_name, folder_files in folder_map.items():
            # Natural sort by original filename
            folder_files.sort(key=lambda f: natural_sort_key(f.filename))

            zip_bytes, quality, size_mb, warn = compress_images_to_zip(folder_files, max_size)

            key = str(uuid.uuid4())
            temp_zips[key] = {
                'data': zip_bytes,
                'name': folder_name
            }
            cleanup_after_delay(key)

            results.append({
                'folder': folder_name,
                'key': key,
                'size_mb': round(size_mb, 2),
                'quality': quality,
                'warn': warn
            })

        return jsonify({'results': results})

    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/download/<key>', methods=['GET'])
def download(key):
    entry = temp_zips.get(key)
    if not entry:
        return jsonify({'error': 'File not found or expired'}), 404

    buf = io.BytesIO(entry['data'])
    name = entry['name']
    return send_file(
        buf,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f"{name}.zip"
    )


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)