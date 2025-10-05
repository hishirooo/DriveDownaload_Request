import sys
import os
import re
import time
import subprocess
import requests
from PyQt6 import QtWidgets, QtCore
from ui_DriveGoogleMultilinkDownloader import Ui_Form_DriveGoogleMultilinkDownloader
from ui_AddLink import Ui_Form_AddLink


# =========================
#  Requests-based Worker
#  (Resume/Pause thật)
# =========================
class DownloadWorker(QtCore.QObject):
    finished = QtCore.pyqtSignal()
    progress_update = QtCore.pyqtSignal(int)               # % file hiện tại
    log_message = QtCore.pyqtSignal(str, str)              # (msg, level)
    update_item_status = QtCore.pyqtSignal(int, str, str)  # (row, status, filename/extra)
    total_update = QtCore.pyqtSignal(str)                  # "Total: n/total"
    speed_update = QtCore.pyqtSignal(str)                  # "4.10MB/s"

    def __init__(self, links_data, save_path):
        super().__init__()
        self.links_data = links_data  # [(url, row_index)]
        self.save_path = save_path
        self._is_paused = False
        self._is_stopped = False

    # ------- public controls -------
    def pause(self):
        self._is_paused = True
        self.log_message.emit("⏸️ Paused.", "INFO")

    def resume(self):
        self._is_paused = False
        self.log_message.emit("▶️ Resumed.", "INFO")

    def stop(self):
        self._is_stopped = True
        self.log_message.emit("🛑 Stopping...", "WARNING")

    # ------- helpers -------
    def _filename_from_headers(self, r, default_name="downloaded"):
        cd = r.headers.get("content-disposition", "")
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd)
        if m:
            try:
                return requests.utils.unquote(m.group(1))
            except Exception:
                pass
        m = re.search(r'filename="?([^"]+)"?', cd)
        if m:
            return m.group(1)
        # fallback theo content-type
        ctype = (r.headers.get("content-type") or "").lower()
        ext = ".zip" if "zip" in ctype else ".rar" if "rar" in ctype else ".7z" if "7z" in ctype else ""
        return default_name + ext

    def _gdrive_id_from_url(self, url: str) -> str | None:
        m = re.search(r"/file/d/([^/]+)/?", url)
        if m:
            return m.group(1)
        m = re.search(r"[?&]id=([^&]+)", url)
        return m.group(1) if m else None

    def _resolve_final_url_and_filename(self, s: requests.Session, url: str) -> tuple[str, str]:
        """
        Trả về (final_url, filename) có thể tải binary từ Google Drive.
        Hỗ trợ confirm qua:
          - cookie download_warning
          - thẻ #uc-download-link
          - form action='https://drive.usercontent.google.com/download' + inputs
          - href="/uc?export=download&confirm=...&id=..."
        Đồng thời hoạt động cho URL ngoài Drive (lấy tên từ header).
        """
        fid = self._gdrive_id_from_url(url)
        if not fid:
            # Không phải link Drive -> trả về theo headers chuẩn
            r = s.get(url, allow_redirects=True)
            filename = self._filename_from_headers(r, "downloaded")
            final_url = r.url
            r.close()
            return final_url, filename

        base = f"https://drive.google.com/uc?id={fid}&export=download"
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": "*/*",
            "Referer": "https://drive.google.com/",
        }

        # Lần 1: không stream để đọc HTML/headers
        r = s.get(base, headers=headers, allow_redirects=True)

        def redo(u, params=None):
            try:
                r.close()
            except Exception:
                pass
            return s.get(u, headers=headers, params=params or {}, allow_redirects=True)

        # 1) Nếu có cookie confirm
        token = None
        for k, v in r.cookies.items():
            if k.startswith("download_warning"):
                token = v
                break
        if token:
            r = redo(base, {"confirm": token})

        ctype = (r.headers.get("content-type") or "").lower()
        html = r.text if "text/html" in ctype else ""

        if html:
            # một số thông báo lỗi thường gặp
            if "download quota" in html.lower():
                r.close()
                raise RuntimeError("Google Drive quota exceeded.")
            if "Sign in" in html and "accounts.google.com" in html:
                r.close()
                raise RuntimeError("File requires login (private).")

            # 2) TH1: thẻ uc-download-link
            m = re.search(r'id="uc-download-link".*?href="([^"]+)"', html, flags=re.S)
            if m:
                link = "https://drive.google.com" + m.group(1).replace("&amp;", "&")
                r = redo(link)
                ctype = (r.headers.get("content-type") or "").lower()
                html = r.text if "text/html" in ctype else ""

            # 3) TH2: FORM action tới drive.usercontent.google.com
            if "text/html" in ctype and html:
                fm = re.search(
                    r'<form[^>]+id="download-form"[^>]+action="([^"]+)"[^>]*>(.*?)</form>',
                    html, flags=re.S | re.I
                )
                if fm:
                    action = fm.group(1).replace("&amp;", "&")
                    inner = fm.group(2)
                    # gom các input name/value
                    params = {}
                    for name, val in re.findall(r'<input[^>]+name="([^"]+)"[^>]+value="([^"]*)"', inner, flags=re.I):
                        params[name] = val
                    # đảm bảo các tham số tối thiểu
                    params.setdefault("id", fid)
                    params.setdefault("export", "download")
                    final_url = action if action.startswith("http") else ("https://drive.google.com" + action)
                    r = redo(final_url, params)
                    ctype = (r.headers.get("content-type") or "").lower()
                    html = r.text if "text/html" in ctype else ""

            # 4) TH3: href="/uc?export=download&confirm=...&id=..."
            if "text/html" in ctype and html:
                m = re.search(r'href="(/uc\?export=download[^"]+)"', html)
                if m:
                    link = "https://drive.google.com" + m.group(1).replace("&amp;", "&")
                    r = redo(link)

        # Đến đây kỳ vọng là phản hồi nhị phân
        filename = self._filename_from_headers(r, fid)
        final_url = r.url
        r.close()
        return final_url, filename

    def _open_stream_with_resume(self, s: requests.Session, final_url: str, part_path: str):
        """
        Bước 2 (CÓ Range, stream=True):
        Mở stream dữ liệu thực; trả về (response, total_size, start_pos).
        """
        start_pos = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": "*/*",
            "Referer": "https://drive.google.com/",
        }
        if start_pos > 0:
            headers["Range"] = f"bytes={start_pos}-"

        r = s.get(final_url, headers=headers, stream=True, allow_redirects=True)
        r.raise_for_status()

        total = None
        if r.status_code == 206:  # Partial
            cr = r.headers.get("Content-Range")
            if cr:
                m = re.search(r"/(\d+)$", cr)
                if m:
                    total = int(m.group(1))
        else:
            cl = r.headers.get("content-length")
            total = int(cl) if cl and cl.isdigit() else None
            if start_pos > 0:
                # server không hỗ trợ resume -> restart
                start_pos = 0

        return r, total, start_pos

    def _download_one(self, url: str, dest_dir: str, row: int) -> str:
        os.makedirs(dest_dir, exist_ok=True)
        s = requests.Session()

        # Resolve final URL + filename (không Range)
        final_url, filename = self._resolve_final_url_and_filename(s, url)
        part_path = os.path.join(dest_dir, filename + ".part")
        final_path = os.path.join(dest_dir, filename)

        # Hiển thị tên file
        self.update_item_status.emit(row, "Downloading...", filename)

        while True:
            if self._is_stopped:
                raise RuntimeError("Stopped by user")

            while self._is_paused and not self._is_stopped:
                time.sleep(0.2)

            # Mở stream có Range
            r, total_size, start_pos = self._open_stream_with_resume(s, final_url, part_path)

            downloaded = start_pos
            t0 = time.time()
            last_emit = 0.0

            def emit_progress():
                if total_size and total_size > 0:
                    pct = int(downloaded * 100 / total_size)
                else:
                    # không biết total -> chỉ báo tăng dần, nhưng không vượt 99
                    pct = min(99, int((downloaded / max(downloaded, 1)) * 100))
                self.progress_update.emit(max(0, min(100, pct)))

            emit_progress()
            self.speed_update.emit("—")

            mode = "ab" if start_pos > 0 else "wb"
            with open(part_path, mode) as f:
                for chunk in r.iter_content(chunk_size=256 * 1024):
                    if self._is_stopped:
                        r.close()
                        raise RuntimeError("Stopped by user")
                    if self._is_paused:
                        r.close()
                        break
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)

                    now = time.time()
                    if now - last_emit >= 0.3:
                        emit_progress()
                        mbps = (downloaded - start_pos) / max(now - t0, 1e-6) / (1024 * 1024)
                        self.speed_update.emit(f"{mbps:.2f}MB/s")
                        last_emit = now

                if self._is_paused:
                    continue  # mở lại với Range

            # Hoàn tất?
            if total_size is None:
                break
            if downloaded >= total_size:
                break

        # finalize
        self.progress_update.emit(100)
        self.speed_update.emit("—")
        try:
            os.replace(part_path, final_path)
        except Exception:
            final_path = part_path
        return final_path

    # ------- main loop -------
    @QtCore.pyqtSlot()
    def run(self):
        total = len(self.links_data)
        done = 0
        self.log_message.emit("Starting download process (RESUME mode)...", "INFO")
        os.makedirs(self.save_path, exist_ok=True)

        for i, (url, row) in enumerate(self.links_data, start=1):
            if self._is_stopped:
                self.log_message.emit("Download stopped by user.", "WARNING")
                break

            self.progress_update.emit(0)
            self.speed_update.emit("—")
            self.update_item_status.emit(row, "Downloading...", "Preparing...")
            self.log_message.emit(f"Processing link {i}/{total}: {url}", "INFO")

            try:
                out = self._download_one(url, self.save_path, row)
                name = os.path.basename(out)
                self.update_item_status.emit(row, "Completed", name)
                self.log_message.emit(f"✅ Downloaded: {name}", "SUCCESS")
                done += 1
                self.total_update.emit(f"Total: {done}/{total}")
            except Exception as e:
                self.update_item_status.emit(row, "Failed", "Error")
                self.log_message.emit(f"❌ Error: {e}", "ERROR")

        self.log_message.emit(f"All downloads attempted. Successfully downloaded {done} out of {total} links.", "INFO")
        self.finished.emit()


# =========================
#  Gdown-based Worker
#  (Nhanh, không Pause)
# =========================
class GdownWorker(QtCore.QObject):
    finished = QtCore.pyqtSignal()
    progress_update = QtCore.pyqtSignal(int)
    log_message = QtCore.pyqtSignal(str, str)
    update_item_status = QtCore.pyqtSignal(int, str, str)
    total_update = QtCore.pyqtSignal(str)
    speed_update = QtCore.pyqtSignal(str)

    def __init__(self, links_data, save_path):
        super().__init__()
        self.links_data = links_data
        self.save_path = save_path
        self._is_stopped = False

    def stop(self):
        self._is_stopped = True
        self.log_message.emit("🛑 Stopping...", "WARNING")

    # pause/resume: no-op trong fast mode
    def pause(self):  self.log_message.emit("Pause is disabled in Fast (gdown) mode.", "INFO")
    def resume(self): self.log_message.emit("Pause is disabled in Fast (gdown) mode.", "INFO")

    def _to_direct(self, url: str) -> str:
        m = re.search(r"/file/d/([A-Za-z0-9_-]+)", url)
        if m:
            return f"https://drive.google.com/uc?id={m.group(1)}&export=download"
        m = re.search(r"[?&]id=([^&]+)", url)
        return f"https://drive.google.com/uc?id={m.group(1)}&export=download" if m else url

    @QtCore.pyqtSlot()
    def run(self):
        total = len(self.links_data)
        done = 0
        os.makedirs(self.save_path, exist_ok=True)
        self.log_message.emit("Starting download process (FAST mode via gdown)...", "INFO")

        for i, (url, row) in enumerate(self.links_data, start=1):
            if self._is_stopped:
                break

            direct = self._to_direct(url)
            # Cho phép gdown tự đặt đúng tên -> -O <folder/>
            out_folder = self.save_path if self.save_path.endswith(os.sep) else self.save_path + os.sep
            cmd = [sys.executable, "-m", "gdown", direct, "-O", out_folder, "--fuzzy"]

            self.progress_update.emit(0)
            self.speed_update.emit("—")
            self.update_item_status.emit(row, "Downloading...", "Preparing...")
            self.log_message.emit(f"Processing link {i}/{total}: {url}", "INFO")

            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, encoding="utf-8", errors="replace"
            )
            filename = None
            try:
                assert proc.stdout is not None
                last_emit = 0.0
                for line in proc.stdout:
                    s = line.strip()
                    if self._is_stopped:
                        proc.terminate()
                        raise RuntimeError("Stopped by user")

                    # tên file từ "To: ..."
                    if s.startswith("To:"):
                        tail = s.split("To:", 1)[1].strip()
                        filename = os.path.basename(tail.replace("\\", "/"))
                        self.update_item_status.emit(row, "Downloading...", filename)
                        continue

                    # % tiến độ từ "39%|"
                    m = re.match(r"^(\d+)%\|", s)
                    if m:
                        pct = int(m.group(1))
                        self.progress_update.emit(pct)
                        # tốc độ ở cuối dòng trong []
                        msp = re.search(r"\[(.*?)\]$", s)
                        if msp:
                            ms = re.search(r"([0-9.]+\s*[KMG]?B/s)", msp.group(1))
                            if ms:
                                now = time.time()
                                if now - last_emit >= 0.3:
                                    self.speed_update.emit(ms.group(1).replace(" ", ""))
                                    last_emit = now
                        continue

                    # lọc log ồn
                    if (s == "Downloading..." or s == "" or
                        s.startswith("From") or s.startswith("Processing") or s.startswith("Checking")):
                        continue

                    self.log_message.emit(s, "INFO")

                proc.wait()
                if proc.returncode != 0:
                    raise RuntimeError(f"gdown exited with code {proc.returncode}")

                self.progress_update.emit(100)
                self.speed_update.emit("—")
                shown = filename or "Downloaded file"
                self.update_item_status.emit(row, "Completed", shown)
                self.log_message.emit(f"✅ Downloaded: {shown}", "SUCCESS")
                done += 1
                self.total_update.emit(f"Total: {done}/{total}")

            except Exception as e:
                if proc and proc.poll() is None:
                    proc.kill()
                self.update_item_status.emit(row, "Failed", "Error")
                self.log_message.emit(f"❌ Error: {e}", "ERROR")

        self.log_message.emit(f"All downloads attempted. Successfully downloaded {done} out of {total} links.", "INFO")
        self.finished.emit()


# =========================
#          Main UI
# =========================
class DriveDownloaderMainWindow(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.ui = Ui_Form_DriveGoogleMultilinkDownloader()
        self.ui.setupUi(self)

        self.download_thread = None
        self.worker = None
        self.is_downloading = False
        self.current_links_data = []  # Stores (link_text, row_index)
        self.ui.label_Total.setText("Total: 0/0")

        # Default download directory
        default_save = os.path.join(os.path.expanduser("~"), "Downloads", "DriveGoogleDownloads")
        os.makedirs(default_save, exist_ok=True)
        self.ui.lineEdit_DestinationFolder.setText(default_save)

        self._connect_signals()
        self._setup_table_widget()
        self._update_download_buttons_state()

    def _connect_signals(self):
        self.ui.pushButton_Add.clicked.connect(self._open_add_link_form)
        self.ui.pushButton_Delete.clicked.connect(self._delete_selected_link)
        self.ui.pushButton_DeleteAll.clicked.connect(self._delete_all_links)
        self.ui.pushButton_Download.clicked.connect(self._start_download)
        self.ui.pushButton_Pause.clicked.connect(self._pause_download)
        self.ui.pushButton_Stop.clicked.connect(self._stop_download)
        self.ui.pushButton_SelectFolder.clicked.connect(self._browse_save_folder)

        # Up/Down/Edit
        self.ui.pushButton_Up.clicked.connect(lambda: self._move_link_in_table(-1))
        self.ui.pushButton_Down.clicked.connect(lambda: self._move_link_in_table(1))
        self.ui.pushButton_Edit.clicked.connect(self._edit_selected_link)

        # Toggle chế độ resume -> cập nhật UI ngay
        self.ui.checkBox_EnableResume.stateChanged.connect(lambda _: self._update_download_buttons_state())

    def _setup_table_widget(self):
        self.ui.tableWidget_ListLinkDriveGoogle.setColumnWidth(0, 400)  # Link
        self.ui.tableWidget_ListLinkDriveGoogle.setColumnWidth(1, 150)  # Status
        self.ui.tableWidget_ListLinkDriveGoogle.setColumnWidth(2, 150)  # ETA/Filename
        self.ui.tableWidget_ListLinkDriveGoogle.horizontalHeader().setStretchLastSection(True)

    def _open_add_link_form(self):
        self.add_link_window = AddLinkWindow(self)
        self.add_link_window.links_added.connect(self._add_links_to_table)
        self.add_link_window.exec()

    def _add_links_to_table(self, new_links):
        current_row_count = self.ui.tableWidget_ListLinkDriveGoogle.rowCount()
        for i, link in enumerate(new_links):
            row_index = current_row_count + i
            self.ui.tableWidget_ListLinkDriveGoogle.insertRow(row_index)
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row_index, 0, QtWidgets.QTableWidgetItem(link))
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row_index, 1, QtWidgets.QTableWidgetItem("Pending"))
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row_index, 2, QtWidgets.QTableWidgetItem("N/A"))
            self.current_links_data.append((link, row_index))

        self._log_message(f"Added {len(new_links)} new links to the list.", "INFO")

    def _delete_selected_link(self):
        table = self.ui.tableWidget_ListLinkDriveGoogle
        selected_rows = sorted(list(set(index.row() for index in table.selectedIndexes())), reverse=True)
        if not selected_rows:
            self._log_message("No link selected to delete.", "WARNING")
            return

        for row in selected_rows:
            link_item = table.item(row, 0)
            if link_item:
                link_text = link_item.text()
                table.removeRow(row)
                self._log_message(f"Deleted link: {link_text}", "INFO")

        self._reindex_links_data()

    def _reindex_links_data(self):
        new_links_data = []
        table = self.ui.tableWidget_ListLinkDriveGoogle
        for r in range(table.rowCount()):
            link_item = table.item(r, 0)
            if link_item:
                link_text = link_item.text()
                new_links_data.append((link_text, r))
        self.current_links_data = new_links_data

    def _move_link_in_table(self, direction):  # -1: Up, +1: Down
        table = self.ui.tableWidget_ListLinkDriveGoogle
        selected_rows = sorted(list(set(index.row() for index in table.selectedIndexes())))
        if not selected_rows or len(selected_rows) != 1:
            self._log_message("Please select exactly one link to move.", "WARNING")
            return

        current_row = selected_rows[0]
        new_row = current_row + direction
        if not (0 <= new_row < table.rowCount()):
            return

        for col in range(table.columnCount()):
            current_item = table.takeItem(current_row, col)
            new_item = table.takeItem(new_row, col)
            table.setItem(current_row, col, new_item)
            table.setItem(new_row, col, current_item)

        table.selectRow(new_row)
        self._reindex_links_data()
        self._log_message(f"Moved link from row {current_row + 1} to {new_row + 1}.", "INFO")

    def _edit_selected_link(self):
        selected_items = self.ui.tableWidget_ListLinkDriveGoogle.selectedItems()
        if not selected_items or len(selected_items) > 1:
            self._log_message("Please select exactly one link to edit.", "WARNING")
            return

        current_row = selected_items[0].row()
        current_link_item = self.ui.tableWidget_ListLinkDriveGoogle.item(current_row, 0)

        if current_link_item:
            old_link = current_link_item.text()
            new_link, ok = QtWidgets.QInputDialog.getText(
                self, "Edit Link", "Edit Google Drive Link:", QtWidgets.QLineEdit.EchoMode.Normal, old_link
            )
            if ok and new_link != old_link:
                self.ui.tableWidget_ListLinkDriveGoogle.setItem(current_row, 0, QtWidgets.QTableWidgetItem(new_link))
                self.ui.tableWidget_ListLinkDriveGoogle.setItem(current_row, 1, QtWidgets.QTableWidgetItem("Pending"))
                self.ui.tableWidget_ListLinkDriveGoogle.setItem(current_row, 2, QtWidgets.QTableWidgetItem("N/A"))
                self._reindex_links_data()
                self._log_message(f"Edited row {current_row + 1}: '{old_link}' -> '{new_link}'", "INFO")
            elif ok:
                self._log_message("Link not changed.", "INFO")
            else:
                self._log_message("Edit cancelled.", "INFO")

    def _delete_all_links(self):
        reply = QtWidgets.QMessageBox.question(
            self, 'Delete All',
            "Are you sure you want to delete all links?",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No
        )
        if reply == QtWidgets.QMessageBox.StandardButton.Yes:
            self.ui.tableWidget_ListLinkDriveGoogle.setRowCount(0)
            self.current_links_data = []
            self._log_message("All links deleted.", "INFO")

    def _log_message(self, message, level="INFO"):
        self.ui.textEdit_Log.append(f"[{level}] {message}")
        self.ui.textEdit_Log.verticalScrollBar().setValue(self.ui.textEdit_Log.verticalScrollBar().maximum())

    def _update_progress_bar(self, value):
        self.ui.progressBar.setValue(value)

    def _update_table_item_status(self, row, status, eta_or_filename):
        table = self.ui.tableWidget_ListLinkDriveGoogle
        if 0 <= row < table.rowCount():
            table.setItem(row, 1, QtWidgets.QTableWidgetItem(status))
            table.setItem(row, 2, QtWidgets.QTableWidgetItem(eta_or_filename))
        else:
            self._log_message(f"Attempted to update non-existent row {row}.", "WARNING")

    def _browse_save_folder(self):
        initial_dir = self.ui.lineEdit_DestinationFolder.text()
        if not initial_dir or not os.path.exists(initial_dir):
            initial_dir = os.path.expanduser("~")
        folder_selected = QtWidgets.QFileDialog.getExistingDirectory(self, "Select Destination Folder", initial_dir)
        if folder_selected:
            self.ui.lineEdit_DestinationFolder.setText(folder_selected)
            self._log_message(f"Destination folder set to: {folder_selected}", "INFO")

    def _start_download(self):
        if self.is_downloading:
            self._log_message("A download is already in progress.", "WARNING")
            return

        save_path = self.ui.lineEdit_DestinationFolder.text().strip()
        if not save_path:
            self._log_message("Please select a destination folder.", "ERROR")
            return

        # Đồng bộ lại từ bảng
        self._reindex_links_data()

        # CHỈ tải các hàng Pending hoặc Failed
        links_to_download = []
        table = self.ui.tableWidget_ListLinkDriveGoogle
        for r in range(table.rowCount()):
            link_item = table.item(r, 0)
            status_item = table.item(r, 1)
            if not link_item:
                continue
            status_text = status_item.text() if status_item else "Pending"
            if status_text in ("Pending", "Failed"):
                links_to_download.append((link_item.text(), r))

        if not links_to_download:
            self._log_message("Nothing to download (no Pending/Failed items).", "INFO")
            return

        # Reset hiển thị cho các hàng sẽ tải
        for _, r in links_to_download:
            table.setItem(r, 1, QtWidgets.QTableWidgetItem("Pending"))
            table.setItem(r, 2, QtWidgets.QTableWidgetItem("N/A"))

        # Chuẩn bị UI
        self.is_downloading = True
        self._update_download_buttons_state()
        self.ui.textEdit_Log.clear()
        self.ui.progressBar.setValue(0)
        self.ui.label_Speed.setText("Speed: —")
        self.ui.label_Total.setText(f"Total: 0/{len(links_to_download)}")

        # Tạo thread & chọn worker theo checkbox
        self.download_thread = QtCore.QThread()
        resume_mode = self.ui.checkBox_EnableResume.isChecked()
        if resume_mode:
            self.worker = DownloadWorker(links_to_download, save_path)   # requests + Range
            self.ui.pushButton_Pause.setVisible(True)
            self.ui.pushButton_Pause.setEnabled(True)
            self._log_message("⚙️ Resume mode enabled (requests + Range).", "INFO")
        else:
            self.worker = GdownWorker(links_to_download, save_path)      # gdown nhanh
            self.ui.pushButton_Pause.setVisible(False)
            self.ui.pushButton_Pause.setEnabled(False)
            self._log_message("⚡ Fast mode enabled (gdown).", "INFO")

        self.worker.moveToThread(self.download_thread)

        # Kết nối signals
        self.download_thread.started.connect(self.worker.run)
        self.worker.finished.connect(self.download_thread.quit)
        self.worker.finished.connect(self.worker.deleteLater)
        self.download_thread.finished.connect(self.download_thread.deleteLater)
        self.download_thread.finished.connect(self._download_finished)

        self.worker.progress_update.connect(self._update_progress_bar)
        self.worker.log_message.connect(self._log_message)
        self.worker.update_item_status.connect(self._update_table_item_status)
        self.worker.total_update.connect(lambda t: self.ui.label_Total.setText(t))
        self.worker.speed_update.connect(lambda s: self.ui.label_Speed.setText(f"Speed: {s}"))

        self.download_thread.start()
        self._log_message(f"Download initiated. {len(links_to_download)} item(s).", "INFO")

    def _download_finished(self):
        self.is_downloading = False
        self._update_download_buttons_state()
        self._log_message("Download process completed or stopped.", "INFO")
        self.download_thread = None
        self.worker = None

    def _pause_download(self):
        # Chỉ có tác dụng ở Resume mode (nút Pause đã ẩn trong Fast mode)
        if self.worker and self.is_downloading:
            # xác định có attribute _is_paused không (GdownWorker vẫn có nhưng no-op)
            if getattr(self.worker, "_is_paused", False):
                self.worker.resume()
                self.ui.pushButton_Pause.setText("PAUSE")
            else:
                # Tạm gọi pause -> với GdownWorker sẽ log no-op
                try:
                    self.worker.pause()
                    # Nếu là DownloadWorker thật, đổi nhãn
                    if isinstance(self.worker, DownloadWorker):
                        self.ui.pushButton_Pause.setText("RESUME")
                except Exception:
                    pass
        else:
            self._log_message("No active download to pause/resume.", "WARNING")

    def _stop_download(self):
        if self.worker and self.is_downloading:
            try:
                self.worker.stop()
            except Exception:
                pass
        else:
            self._log_message("No active download to stop.", "WARNING")

    def _update_download_buttons_state(self):
        self.ui.pushButton_Download.setEnabled(not self.is_downloading)
        self.ui.pushButton_Stop.setEnabled(self.is_downloading)

        # Ẩn/hiện Pause theo chế độ tại thời điểm hiện tại
        resume_mode = self.ui.checkBox_EnableResume.isChecked()
        self.ui.pushButton_Pause.setVisible(resume_mode)
        self.ui.pushButton_Pause.setEnabled(self.is_downloading and resume_mode)

        can_modify_table = not self.is_downloading
        self.ui.pushButton_Add.setEnabled(can_modify_table)
        self.ui.pushButton_Delete.setEnabled(can_modify_table)
        self.ui.pushButton_DeleteAll.setEnabled(can_modify_table)
        self.ui.pushButton_Up.setEnabled(can_modify_table)
        self.ui.pushButton_Down.setEnabled(can_modify_table)
        self.ui.pushButton_Edit.setEnabled(can_modify_table)
        self.ui.pushButton_SelectFolder.setEnabled(can_modify_table)
        self.ui.lineEdit_DestinationFolder.setEnabled(can_modify_table)

        if not self.is_downloading:
            self.ui.pushButton_Pause.setText("PAUSE")  # reset nhãn

    def _update_total_label(self, text: str):
        self.ui.label_Total.setText(text)


# =========================
#      Add Link dialog
# =========================
class AddLinkWindow(QtWidgets.QDialog):
    links_added = QtCore.pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.ui = Ui_Form_AddLink()
        self.ui.setupUi(self)
        self.setFixedSize(self.size())
        self._connect_signals()

    def _connect_signals(self):
        self.ui.pushButton_OK.clicked.connect(self._emit_links_and_close)
        self.ui.pushButton_Cancel.clicked.connect(self.close)
        # Không có checkbox_EnableResume ở dialog này -> không nối gì ở đây

    def _emit_links_and_close(self):
        links_text = self.ui.textEdit_ListLink.toPlainText()
        if "," in links_text:
            links = [link.strip() for link in links_text.split(",") if link.strip()]
        else:
            links = [link.strip() for link in links_text.splitlines() if link.strip()]
        if links:
            self.links_added.emit(links)
        self.accept()


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    main_window = DriveDownloaderMainWindow()
    main_window.show()
    sys.exit(app.exec())
