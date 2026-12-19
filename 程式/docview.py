# -*- coding: utf-8 -*-
"""
看檔 App 的文件預覽：Word／PowerPoint／Excel 用這台電腦的 Office 轉成 PDF，再把每一頁畫成圖片給手機看。

- PDF 本身只在記憶體裡處理。
- Office 轉檔一定要有實體檔案，所以會在暫存資料夾放一下，轉完馬上刪掉。
- Office 在背景開（看不到視窗），只開一個專用的 Word／Excel；PowerPoint 只能開一個，
  所以轉完只在你沒開任何簡報時才把它關掉，不會關到你正在用的 PowerPoint。
"""
import collections
import os
import queue
import shutil
import threading
import time

import pymupdf

WORD = {".doc", ".docx", ".rtf", ".odt"}
PPT = {".ppt", ".pptx", ".pps", ".ppsx", ".odp"}
EXCEL = {".xls", ".xlsx", ".csv", ".ods"}
OFFICE = WORD | PPT | EXCEL
CAD = {".dwg", ".dxf"}
HERE = os.path.dirname(os.path.abspath(__file__))
ODA = os.path.join(HERE, "tools", "oda", "ODAFileConverter.exe")
CAD_FONT = "msjh.ttc"          # 微軟正黑體：AutoCAD 的字型沒有中文，統一換成這個
MAX_CACHE = 150 * 1024 * 1024


def kind_of(name):
    ext = os.path.splitext(name)[1].lower()
    if ext == ".pdf":
        return "pdf"
    if ext in CAD:
        return "cad"
    return "office" if ext in OFFICE else ""


def cad_to_pdf(src, work):
    """DWG（先用 ODA File Converter 轉 DXF）→ 用 ezdxf 畫成 PDF，模型空間一頁、每個有東西的配置各一頁"""
    import subprocess
    import ezdxf
    from ezdxf import recover
    from ezdxf.addons.drawing import Frontend, RenderContext, layout, config
    from ezdxf.addons.drawing.pymupdf import PyMuPdfBackend
    dxf = src
    if src.lower().endswith(".dwg"):
        if not os.path.isfile(ODA):
            raise RuntimeError("沒有 DWG 轉換程式（tools/oda）")
        out = os.path.join(work, "dxf")
        os.makedirs(out)
        subprocess.run([ODA, os.path.dirname(src), out, "ACAD2018", "DXF", "0", "1", os.path.basename(src)],
                       timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        found = [f for f in os.listdir(out) if f.lower().endswith(".dxf")]
        if not found:
            raise RuntimeError("DWG 轉換失敗（可能是加密或壞掉的檔案）")
        dxf = os.path.join(out, found[0])
    doc, _ = recover.readfile(dxf)
    for st in doc.styles:
        st.dxf.font = CAD_FONT
        st.dxf.bigfont = ""
    cfg = config.Configuration(background_policy=config.BackgroundPolicy.BLACK,
                               color_policy=config.ColorPolicy.COLOR, min_lineweight=0.15)
    layouts = [doc.modelspace()] + [l for l in doc.layouts if not l.is_modelspace and len(l) > 0]
    result = pymupdf.open()
    for lay in layouts:
        try:
            be = PyMuPdfBackend()
            Frontend(RenderContext(doc), be, config=cfg).draw_layout(lay, finalize=True)
            ext = ezdxf.bbox.extents(lay, fast=True)
            wide = not ext.has_data or ext.size.x >= ext.size.y
            page = layout.Page(420 if wide else 297, 297 if wide else 420, layout.Units.mm,
                               margins=layout.Margins.all(6))
            one = pymupdf.open(stream=be.get_pdf_bytes(page, settings=layout.Settings(fit_page=True)), filetype="pdf")
            result.insert_pdf(one)
        except Exception:
            if lay is layouts[0]:
                raise
    if result.page_count == 0:
        raise RuntimeError("圖面是空的")
    return result.tobytes()


class _OfficeWorker:
    """所有 Office 動作都在同一條執行緒（COM 的規定）"""

    def __init__(self):
        self.q = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def convert(self, src, out, timeout=180):
        done = queue.Queue()
        self.q.put((src, out, done))
        ok, err = done.get(timeout=timeout)
        if not ok:
            raise RuntimeError(err)

    def _run(self):
        import pythoncom
        pythoncom.CoInitialize()
        while True:
            src, out, done = self.q.get()
            try:
                self._one(src, out)
                done.put((True, ""))
            except Exception as ex:
                done.put((False, f"Office 轉檔失敗：{ex}"))

    @staticmethod
    def _one(src, out):
        import win32com.client as wc
        ext = os.path.splitext(src)[1].lower()
        if ext in WORD:
            app = wc.DispatchEx("Word.Application")
            try:
                app.Visible = False
                app.DisplayAlerts = 0
                doc = app.Documents.Open(src, ConfirmConversions=False, ReadOnly=True, AddToRecentFiles=False,
                                         PasswordDocument="__no_password__", Visible=False)
                try:
                    doc.ExportAsFixedFormat(out, 17)            # wdExportFormatPDF
                finally:
                    doc.Close(0)
            finally:
                app.Quit(0)
        elif ext in PPT:
            app = wc.DispatchEx("PowerPoint.Application")
            pres = app.Presentations.Open(src + "::__no_password__", True, False, False)  # 唯讀、不開視窗
            try:
                pres.SaveAs(out, 32)                            # ppSaveAsPDF
            finally:
                pres.Close()
                if app.Presentations.Count == 0:
                    app.Quit()
        elif ext in EXCEL:
            app = wc.DispatchEx("Excel.Application")
            try:
                app.Visible = False
                app.DisplayAlerts = False
                wb = app.Workbooks.Open(src, UpdateLinks=0, ReadOnly=True, Password="__no_password__",
                                        AddToMru=False)
                try:
                    wb.ExportAsFixedFormat(0, out)              # xlTypePDF
                finally:
                    wb.Close(False)
            finally:
                app.Quit()
        else:
            raise RuntimeError("不支援的檔案類型")
        if not os.path.isfile(out):
            raise RuntimeError("Office 沒有產生 PDF")


class DocViewer:
    def __init__(self, tmp_root, log=print):
        self.tmp_root = tmp_root
        self.log = log
        self.office = None
        self.lock = threading.Lock()
        self.busy = {}                                   # path -> Event（同一個檔同時只轉一次）
        self.cache = collections.OrderedDict()           # path -> pdf bytes
        self.size = 0

    def _put(self, path, data):
        with self.lock:
            if path in self.cache:
                return
            self.cache[path] = data
            self.size += len(data)
            while self.size > MAX_CACHE and len(self.cache) > 1:
                _, old = self.cache.popitem(last=False)
                self.size -= len(old)

    def _get(self, path):
        with self.lock:
            if path in self.cache:
                self.cache.move_to_end(path)
                return self.cache[path]
        return None

    def pdf(self, path, fetch_bytes, fetch_file):
        """回傳 PDF 的 bytes。fetch_bytes(path)->bytes；fetch_file(path, local)->下載到 local"""
        data = self._get(path)
        if data is not None:
            return data
        with self.lock:
            ev = self.busy.get(path)
            mine = ev is None
            if mine:
                ev = self.busy[path] = threading.Event()
        if not mine:
            ev.wait(240)
            data = self._get(path)
            if data is None:
                raise RuntimeError("轉檔失敗，請再試一次")
            return data
        try:
            name = path.rsplit("/", 1)[-1]
            if kind_of(name) == "pdf":
                data = fetch_bytes(path)
            elif kind_of(name) == "cad":
                work = os.path.join(self.tmp_root, "_預覽暫存", f"{time.time():.6f}".replace(".", ""))
                os.makedirs(work)
                try:
                    src = os.path.join(work, "src" + os.path.splitext(name)[1].lower())
                    fetch_file(path, src)
                    t = time.time()
                    data = cad_to_pdf(src, work)
                    self.log(f"圖面轉成 PDF：{name}（{time.time() - t:.1f} 秒）")
                finally:
                    shutil.rmtree(work, ignore_errors=True)
            else:
                if self.office is None:
                    self.office = _OfficeWorker()
                work = os.path.join(self.tmp_root, "_預覽暫存", f"{time.time():.6f}".replace(".", ""))
                os.makedirs(work)
                try:
                    src = os.path.join(work, "src" + os.path.splitext(name)[1].lower())
                    out = os.path.join(work, "out.pdf")
                    fetch_file(path, src)
                    t = time.time()
                    self.office.convert(src, out)
                    with open(out, "rb") as f:
                        data = f.read()
                    self.log(f"轉成 PDF：{name}（{time.time() - t:.1f} 秒）")
                finally:
                    shutil.rmtree(work, ignore_errors=True)
            pymupdf.open(stream=data, filetype="pdf").close()      # 確定是正常的 PDF
            self._put(path, data)
            return data
        finally:
            with self.lock:
                self.busy.pop(path, None)
            ev.set()

    @staticmethod
    def pages(data):
        with pymupdf.open(stream=data, filetype="pdf") as d:
            return d.page_count

    @staticmethod
    def page_jpeg(data, n, width=1200):
        with pymupdf.open(stream=data, filetype="pdf") as d:
            if not 0 <= n < d.page_count:
                raise IndexError("沒有這一頁")
            page = d[n]
            zoom = max(0.5, min(4.0, width / max(1.0, page.rect.width)))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            return pix.tobytes("jpeg", jpg_quality=82)
