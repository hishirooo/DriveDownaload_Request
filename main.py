import sys
from PyQt6 import QtWidgets, QtCore, QtGui
from ui_DriveGoogleMultilinkDownloader import Ui_Form_DriveGoogleMultilinkDownloader
from ui_AddLink import Ui_Form_AddLink
import gdown
import os
import threading
import time
import re
import subprocess
# --- DriveDownloader Thread Class ---
import os, re, time, requests
from PyQt6 import QtCore

import os, re, time, requests
from PyQt6 import QtCore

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
        self._last_speed_emit = 0.0

    # ------- public controls -------
    def pause(self):
        self._is_paused = True
        self.log_message.emit("Paused.", "INFO")

    def resume(self):
        self._is_paused = False
        self.log_message.emit("Resumed.", "INFO")

    def stop(self):
        self._is_stopped = True
        self.log_message.emit("Stopping...", "WARNING")

    # ------- helpers -------
    def _gdrive_id_from_url(self, url: str) -> str | None:
        m = re.search(r"/file/d/([^/]+)/", url)
        if m: return m.group(1)
        m = re.search(r"[?&]id=([^&]+)", url)
        return m.group(1) if m else None

    def _direct_url(self, url: str) -> str:
        fid = self._gdrive_id_from_url(url)
        return f"https://drive.google.com/uc?export=download&id={fid}" if fid else url

    def _resolve_final_url_and_filename(self, s: requests.Session, url: str) -> tuple[str, str]:
        """
        Trả về (final_url, filename) có thể tải binary từ Google Drive.
        Hỗ trợ confirm qua:
        - cookie download_warning
        - thẻ #uc-download-link
        - form action='https://drive.usercontent.google.com/download' + inputs
        - href="/uc?export=download&confirm=...&id=..."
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
                r.close(); raise RuntimeError("Google Drive quota exceeded.")
            if "Sign in" in html and "accounts.google.com" in html:
                r.close(); raise RuntimeError("File requires login (private).")

            # 2) TH1: thẻ uc-download-link
            m = re.search(r'id="uc-download-link".*?href="([^"]+)"', html, flags=re.S)
            if m:
                link = "https://drive.google.com" + m.group(1).replace("&amp;", "&")
                r = redo(link)
                ctype = (r.headers.get("content-type") or "").lower()
                html = r.text if "text/html" in ctype else ""

            # 3) TH2: FORM action tới drive.usercontent.google.com (như bạn gửi)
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
        filename = None
        cd = r.headers.get("content-disposition") or ""
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd)
        if m:
            filename = requests.utils.unquote(m.group(1))
        else:
            m = re.search(r'filename="?([^"]+)"?', cd)
            if m:
                filename = m.group(1)
        if not filename:
            mime = (r.headers.get("content-type") or "").lower()
            ext = ".zip" if "zip" in mime else ".rar" if "rar" in mime else ".7z" if "7z" in mime else ""
            filename = fid + ext or fid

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
            last_emit = self._last_speed_emit = 0.0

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
        self.log_message.emit("Starting download process...", "INFO")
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


    # controls
    def pause(self):
        self._is_paused = True
        self.log_message.emit("Paused.", "INFO")

    def resume(self):
        self._is_paused = False
        self.log_message.emit("Resumed.", "INFO")

    def stop(self):
        self._is_stopped = True
        self.log_message.emit("Stopping...", "WARNING")

        
# --- Main Application Window ---
class DriveDownloaderMainWindow(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.ui = Ui_Form_DriveGoogleMultilinkDownloader()
        self.ui.setupUi(self)

        self.download_thread = None
        self.worker = None
        self.is_downloading = False
        self.current_links_data = [] # Stores (link_text, row_index)
        self.ui.label_Total.setText("Total: 0/0")
        
        # Set default download directory and display in lineEdit
        self.default_save_directory = os.path.join(os.path.expanduser("~"), "Downloads", "DriveGoogleDownloads")
        os.makedirs(self.default_save_directory, exist_ok=True) # Ensure default directory exists
        self.ui.lineEdit_DestinationFolder.setText(self.default_save_directory)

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
        
        
        # Connect Up, Down, Edit buttons
        self.ui.pushButton_Up.clicked.connect(lambda: self._move_link_in_table(-1))
        self.ui.pushButton_Down.clicked.connect(lambda: self._move_link_in_table(1))
        self.ui.pushButton_Edit.clicked.connect(self._edit_selected_link)

    def _setup_table_widget(self):
        self.ui.tableWidget_ListLinkDriveGoogle.setColumnWidth(0, 400) # Link column
        self.ui.tableWidget_ListLinkDriveGoogle.setColumnWidth(1, 150) # Status column
        self.ui.tableWidget_ListLinkDriveGoogle.setColumnWidth(2, 150) # ETA/Filename column
        self.ui.tableWidget_ListLinkDriveGoogle.horizontalHeader().setStretchLastSection(True)

    def _open_add_link_form(self):
        # Pass self as parent to center the dialog
        self.add_link_window = AddLinkWindow(self) 
        # Connect the signal from AddLinkWindow to a slot in MainWindow
        self.add_link_window.links_added.connect(self._add_links_to_table)
        self.add_link_window.exec() # Use exec() for modal dialog

    def _add_links_to_table(self, new_links):
        current_row_count = self.ui.tableWidget_ListLinkDriveGoogle.rowCount()
        for i, link in enumerate(new_links):
            row_index = current_row_count + i
            self.ui.tableWidget_ListLinkDriveGoogle.insertRow(row_index)
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row_index, 0, QtWidgets.QTableWidgetItem(link))
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row_index, 1, QtWidgets.QTableWidgetItem("Pending"))
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row_index, 2, QtWidgets.QTableWidgetItem("N/A"))
            # When adding, update current_links_data
            self.current_links_data.append((link, row_index)) 

        self._log_message(f"Added {len(new_links)} new links to the list.", "INFO")

    def _delete_selected_link(self):
        selected_rows = sorted(list(set(index.row() for index in self.ui.tableWidget_ListLinkDriveGoogle.selectedIndexes())), reverse=True)
        if not selected_rows:
            self._log_message("No link selected to delete.", "WARNING")
            return
        
        for row in selected_rows:
            link_item = self.ui.tableWidget_ListLinkDriveGoogle.item(row, 0)
            if link_item:
                link_text = link_item.text()
                self.ui.tableWidget_ListLinkDriveGoogle.removeRow(row)
                self._log_message(f"Deleted link: {link_text}", "INFO")

        self._reindex_links_data() # Re-index after deletion
        
    def _reindex_links_data(self):
        # Rebuild current_links_data from the table widget after modifications
        new_links_data = []
        for r in range(self.ui.tableWidget_ListLinkDriveGoogle.rowCount()):
            link_item = self.ui.tableWidget_ListLinkDriveGoogle.item(r, 0)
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

            # Kiểm tra nếu vị trí mới nằm ngoài phạm vi của bảng
            if not (0 <= new_row < table.rowCount()):
                return

            # Hoán đổi nội dung của các ô giữa hàng hiện tại và hàng mới
            for col in range(table.columnCount()):
                current_item = table.takeItem(current_row, col)
                new_item = table.takeItem(new_row, col)

                table.setItem(current_row, col, new_item)
                table.setItem(new_row, col, current_item)
            
            # Chọn lại hàng đã được di chuyển đến vị trí mới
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
            # QInputDialog for simple text input
            new_link, ok = QtWidgets.QInputDialog.getText(self, "Edit Link", "Edit Google Drive Link:", 
                                                        QtWidgets.QLineEdit.EchoMode.Normal, old_link)
            
            if ok and new_link != old_link:
                self.ui.tableWidget_ListLinkDriveGoogle.setItem(current_row, 0, QtWidgets.QTableWidgetItem(new_link))
                self.ui.tableWidget_ListLinkDriveGoogle.setItem(current_row, 1, QtWidgets.QTableWidgetItem("Pending")) # Reset status
                self.ui.tableWidget_ListLinkDriveGoogle.setItem(current_row, 2, QtWidgets.QTableWidgetItem("N/A"))     # Reset ETA
                self._reindex_links_data() # Re-index after editing
                self._log_message(f"Edited link in row {current_row}: '{old_link}' -> '{new_link}'", "INFO")
            elif ok:
                self._log_message("Link not changed.", "INFO")
            else:
                self._log_message("Edit cancelled.", "INFO")


    def _delete_all_links(self):
        reply = QtWidgets.QMessageBox.question(self, 'Delete All',
                                            "Are you sure you want to delete all links?",
                                            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                                            QtWidgets.QMessageBox.StandardButton.No)
        if reply == QtWidgets.QMessageBox.StandardButton.Yes:
            self.ui.tableWidget_ListLinkDriveGoogle.setRowCount(0)
            self.current_links_data = []
            self._log_message("All links deleted.", "INFO")

    def _log_message(self, message, level="INFO"):
        self.ui.textEdit_Log.append(f"[{level}] {message}")
        self.ui.textEdit_Log.verticalScrollBar().setValue(self.ui.textEdit_Log.verticalScrollBar().maximum()) # Auto-scroll

    def _update_progress_bar(self, value):
        self.ui.progressBar.setValue(value)

    def _update_table_item_status(self, row, status, eta_or_filename):
        # Ensure row exists before attempting to set item
        if 0 <= row < self.ui.tableWidget_ListLinkDriveGoogle.rowCount():
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row, 1, QtWidgets.QTableWidgetItem(status))
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(row, 2, QtWidgets.QTableWidgetItem(eta_or_filename))
        else:
            self._log_message(f"Attempted to update non-existent row {row}. Link might have been deleted.", "WARNING")


    def _browse_save_folder(self):
        # Get initial directory from lineEdit, or default to home directory
        initial_dir = self.ui.lineEdit_DestinationFolder.text()
        if not initial_dir or not os.path.exists(initial_dir):
            initial_dir = os.path.expanduser("~") # Fallback to home if current path is invalid
            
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

        # Luôn đồng bộ lại danh sách từ bảng
        self._reindex_links_data()

        # CHỈ CHỌN NHỮNG LINK CẦN TẢI: Pending hoặc Failed
        links_to_download = []
        for r in range(self.ui.tableWidget_ListLinkDriveGoogle.rowCount()):
            link_item   = self.ui.tableWidget_ListLinkDriveGoogle.item(r, 0)
            status_item = self.ui.tableWidget_ListLinkDriveGoogle.item(r, 1)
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
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(r, 1, QtWidgets.QTableWidgetItem("Pending"))
            self.ui.tableWidget_ListLinkDriveGoogle.setItem(r, 2, QtWidgets.QTableWidgetItem("N/A"))

        # Chuẩn bị UI
        self.is_downloading = True
        self._update_download_buttons_state()
        self.ui.textEdit_Log.clear()
        self.ui.progressBar.setValue(0)
        self.ui.label_Speed.setText("Speed: —")
        self.ui.label_Total.setText(f"Total: 0/{len(links_to_download)}")

        # Tạo thread & worker chỉ với các link cần tải
        self.download_thread = QtCore.QThread()
        self.worker = DownloadWorker(links_to_download, save_path)
        self.worker.moveToThread(self.download_thread)

        # Kết nối signals
        self.download_thread.started.connect(self.worker.run)
        self.worker.finished.connect(self.download_thread.quit)
        self.worker.finished.connect(self.worker.deleteLater)
        self.download_thread.finished.connect(self.download_thread.deleteLater)
        self.download_thread.finished.connect(self._download_finished)

        self.worker.progress_update.connect(self.ui.progressBar.setValue)
        self.worker.log_message.connect(self._log_message)
        self.worker.update_item_status.connect(self._update_table_item_status)
        self.worker.total_update.connect(lambda t: self.ui.label_Total.setText(t))
        # nếu có label_Speed:
        try:
            self.worker.speed_update.connect(lambda s: self.ui.label_Speed.setText(f"Speed: {s}"))
        except Exception:
            pass

        self.download_thread.start()
        self._log_message(f"Download initiated. {len(links_to_download)} item(s).", "INFO")



    def _download_finished(self):
        self.is_downloading = False
        self._update_download_buttons_state()
        self._log_message("Download process completed or stopped.", "INFO")
        self.download_thread = None
        self.worker = None
        
    def _pause_download(self):
        if self.worker and self.is_downloading:
            if self.worker._is_paused:
                self.worker.resume()
                self.ui.pushButton_Pause.setText("PAUSE")
            else:
                self.worker.pause()
                self.ui.pushButton_Pause.setText("RESUME")
        else:
            self._log_message("No active download to pause/resume.", "WARNING")

    def _stop_download(self):
        if self.worker and self.is_downloading:
            self.worker.stop()
            # The _download_finished will be called when the worker actually stops
        else:
            self._log_message("No active download to stop.", "WARNING")

    def _update_download_buttons_state(self):
        # Enable/disable main action buttons
        self.ui.pushButton_Download.setEnabled(not self.is_downloading)
        self.ui.pushButton_Pause.setEnabled(self.is_downloading)
        self.ui.pushButton_Stop.setEnabled(self.is_downloading)
        
        # Enable/disable table modification buttons and folder selection
        can_modify_table = not self.is_downloading
        self.ui.pushButton_Add.setEnabled(can_modify_table)
        self.ui.pushButton_Delete.setEnabled(can_modify_table)
        self.ui.pushButton_DeleteAll.setEnabled(can_modify_table)
        self.ui.pushButton_Up.setEnabled(can_modify_table)
        self.ui.pushButton_Down.setEnabled(can_modify_table)
        self.ui.pushButton_Edit.setEnabled(can_modify_table)

        self.ui.pushButton_SelectFolder.setEnabled(can_modify_table)
        self.ui.lineEdit_DestinationFolder.setEnabled(can_modify_table)

        # Reset pause button text if not downloading
        if not self.is_downloading:
            self.ui.pushButton_Pause.setText("PAUSE") 

    def _update_total_label(self, text: str):
        self.ui.label_Total.setText(text)


# --- Add Link Window (now a QDialog) ---
class AddLinkWindow(QtWidgets.QDialog): # Changed from QWidget to QDialog
    # Custom signal to emit list of links back to the main window
    links_added = QtCore.pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent) # Pass parent for proper dialog behavior
        self.ui = Ui_Form_AddLink()
        self.ui.setupUi(self)
        self.setFixedSize(self.size()) # Make dialog non-resizable
        self._connect_signals()

    def _connect_signals(self):
        self.ui.pushButton_OK.clicked.connect(self._emit_links_and_close)
        self.ui.pushButton_Cancel.clicked.connect(self.close)

    def _emit_links_and_close(self):
        links_text = self.ui.textEdit_ListLink.toPlainText()
        if links_text.find(",") != -1:
            links = [link.strip() for link in links_text.split(',') if link.strip()]
        else:
            links = [link.strip() for link in links_text.split('\n') if link.strip()]
        
        if links:
            self.links_added.emit(links) # Emit the list of links
        
        self.accept() # Use accept() for QDialog when OK is pressed


if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    main_window = DriveDownloaderMainWindow()
    main_window.show()
    sys.exit(app.exec())