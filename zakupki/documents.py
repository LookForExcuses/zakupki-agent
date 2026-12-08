from __future__ import annotations
import hashlib
import io
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path


def read_document(path, cfg, depth=0):
    path = Path(path)
    ext = path.suffix.lower()
    warnings, parts = [], []
    try:
        if path.stat().st_size > cfg['max_download_bytes']:
            return '', ['Файл превышает лимит размера: ' + path.name]
        if ext == '.pdf':
            import pdfplumber
            with pdfplumber.open(path) as pdf:
                if len(pdf.pages) > cfg['max_pdf_pages']:
                    warnings.append('PDF превышает лимит страниц: ' + path.name)
                for n, page in enumerate(pdf.pages[:cfg['max_pdf_pages']], 1):
                    text = page.extract_text() or ''
                    if len(text.strip()) < 20:
                        if not shutil.which('tesseract'):
                            warnings.append(f'OCR недоступен: {path.name}, страница {n}')
                        else:
                            try:
                                with tempfile.TemporaryDirectory() as tmp:
                                    image = Path(tmp) / 'page.png'
                                    page.to_image(resolution=160).original.save(image)
                                    p = subprocess.run(['tesseract', str(image), 'stdout', '-l', 'rus+eng'],
                                                       capture_output=True, text=True, timeout=90)
                                    if p.returncode:
                                        raise RuntimeError('Ошибка Tesseract; проверьте rus+eng')
                                    text = p.stdout
                            except Exception:
                                warnings.append(f'Не прочитан скан: {path.name}, страница {n}')
                    parts.append(f'Страница {n}\n{text}')
        elif ext == '.docx':
            from docx import Document
            d = Document(path)
            parts.extend(p.text for p in d.paragraphs)
            for n, table in enumerate(d.tables, 1):
                parts.append(f'Таблица {n}')
                parts.extend(' | '.join(c.text for c in row.cells) for row in table.rows)
        elif ext == '.xlsx':
            from openpyxl import load_workbook
            wb = load_workbook(path, read_only=True, data_only=False)
            try:
                for sheet in wb:
                    parts.append('Лист ' + sheet.title)
                    for row in sheet.iter_rows(values_only=True):
                        parts.append(' | '.join('' if v is None else str(v) for v in row))
                        if sum(map(len, parts)) > cfg['max_text_chars']:
                            warnings.append('XLSX превышает лимит текста: ' + path.name)
                            break
            finally:
                wb.close()
        elif ext in ('.doc', '.xls', '.rtf', '.odt'):
            if not shutil.which('libreoffice'):
                return '', ['LibreOffice недоступен для ' + path.name]
            with tempfile.TemporaryDirectory() as tmp:
                target = 'xlsx' if ext == '.xls' else 'docx'
                profile = (Path(tmp) / 'profile').as_uri()
                result = subprocess.run(['libreoffice', '-env:UserInstallation=' + profile,
                                         '--headless', '--convert-to', target, '--outdir', tmp, str(path.resolve())],
                                        capture_output=True, timeout=90)
                converted = Path(tmp) / (path.stem + '.' + target)
                if result.returncode or not converted.exists():
                    return '', ['Не удалось преобразовать ' + path.name]
                return read_document(converted, cfg, depth)
        elif ext == '.zip':
            if depth >= cfg['max_archive_depth']:
                return '', ['Превышена глубина архива: ' + path.name]
            with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory() as tmp:
                infos = [i for i in z.infolist() if not i.is_dir()]
                if len(infos) > cfg['max_files'] or sum(i.file_size for i in infos) > cfg['max_archive_bytes']:
                    return '', ['Архив превышает лимиты: ' + path.name]
                for i, member in enumerate(infos):
                    # No archive-controlled path is ever used as a filesystem target.
                    dest = Path(tmp) / (str(i) + Path(member.filename).suffix.lower())
                    dest.write_bytes(z.read(member))
                    text, notes = read_document(dest, cfg, depth + 1)
                    parts.append('Файл ' + member.filename + '\n' + text)
                    warnings.extend(notes)
        elif ext in ('.png', '.jpg', '.jpeg', '.tif', '.tiff'):
            if not shutil.which('tesseract'):
                return '', ['OCR недоступен: ' + path.name]
            p = subprocess.run(['tesseract', str(path), 'stdout', '-l', 'rus+eng'], capture_output=True, text=True, timeout=90)
            if p.returncode:
                return '', ['Ошибка OCR: ' + path.name]
            parts.append(p.stdout)
        elif ext in ('.txt', '.csv'):
            parts.append(path.read_text(encoding='utf-8-sig', errors='replace'))
        else:
            return '', ['Не поддерживается формат: ' + path.name]
    except Exception as e:
        return '', [f'Не прочитан {path.name}: {type(e).__name__}']
    text = '\n'.join(parts).strip()
    if len(text) > cfg['max_text_chars']:
        warnings.append('Текст превышает лимит: ' + path.name)
        text = text[:cfg['max_text_chars']]
    if not text:
        warnings.append('Нет извлечённого текста: ' + path.name)
    return text, warnings


def document_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
