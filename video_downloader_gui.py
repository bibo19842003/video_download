import os
import re
import sys
import requests
import threading
from urllib.parse import urljoin, urlparse, parse_qs
from bs4 import BeautifulSoup
import m3u8
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QTextEdit, QProgressBar,
    QGroupBox, QCheckBox, QSpinBox, QSplitter, QScrollArea,
    QGridLayout, QFrame
)
from PySide6.QtCore import Qt, QThread, Signal, QObject
from PySide6.QtGui import QFont, QColor, QPalette


class DownloadWorker(QObject):
    """后台下载工作线程"""
    log_signal = Signal(str)
    progress_signal = Signal(int, int)  # 当前视频的片段进度 (current, total)
    overall_progress_signal = Signal(int, int)  # 整体集数进度 (current, total)
    finished_signal = Signal(bool, str)
    episode_finished_signal = Signal(str, bool)
    
    def __init__(self, url, save_dir, episodes, max_workers=10):
        super().__init__()
        self.url = url
        self.save_dir = save_dir
        self.episodes = episodes
        self.max_workers = max_workers
        self._is_running = True
    
    def stop(self):
        self._is_running = False
    
    def safe_print(self, text):
        self.log_signal.emit(text)
    
    def sanitize_filename(self, filename):
        invalid_chars = r'[<>:"/\\|?*]'
        return re.sub(invalid_chars, '_', filename)
    
    def get_video_info(self, url):
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
        }
        response = requests.get(url, headers=headers)
        response.encoding = 'utf-8'
        soup = BeautifulSoup(response.text, 'html.parser')
        
        title = soup.find('h1')
        if title:
            title = title.text.strip()
        else:
            h1_tags = soup.find_all('h1')
            if h1_tags:
                title = h1_tags[0].text.strip()
            else:
                title = 'video'
        
        episodes = []
        playline_section = soup.find('h4', string=re.compile('播放线路'))
        if playline_section:
            parent = playline_section.parent
            links = parent.find_all('a')
            for link in links:
                episode_name = link.text.strip()
                if episode_name and not episode_name.startswith('http'):
                    href = link.get('href')
                    if href:
                        full_url = urljoin(url, href)
                        episodes.append({
                            'name': episode_name,
                            'url': full_url
                        })
        
        if not episodes:
            all_links = soup.find_all('a')
            for link in all_links:
                episode_name = link.text.strip()
                if episode_name and re.match(r'^\s*第\s*\d+\s*集\s*$', episode_name):
                    href = link.get('href')
                    if href and '/p/' in href:
                        full_url = urljoin(url, href)
                        if not any(ep['url'] == full_url for ep in episodes):
                            episodes.append({
                                'name': episode_name,
                                'url': full_url
                            })
        
        return title, episodes
    
    def get_play_url(self, episode_url):
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://www.yhmg.cc/'
        }
        response = requests.get(episode_url, headers=headers)
        response.encoding = 'utf-8'
        
        playline_match = re.search(r'/openapi/playline/(\d+)', response.text)
        if playline_match:
            playline_id = playline_match.group(1)
            api_url = f'https://www.yhmg.cc/openapi/playline/{playline_id}'
            api_response = requests.get(api_url, headers=headers)
            try:
                data = api_response.json()
                if 'url' in data:
                    play_url = data['url']
                    return self.resolve_play_url(play_url, headers)
            except:
                pass
        
        m3u8_match = re.search(r'(https?://[^\s"\']+?\.m3u8)', response.text)
        if m3u8_match:
            play_url = m3u8_match.group(1)
            return self.resolve_play_url(play_url, headers)
        
        return None
    
    def resolve_play_url(self, play_url, headers):
        parsed = urlparse(play_url)
        if parsed.query:
            params = parse_qs(parsed.query)
            if 'url' in params:
                extracted = params['url'][0]
                if '.m3u8' in extracted:
                    return extracted
        
        try:
            response = requests.head(play_url, headers=headers, allow_redirects=True, timeout=10)
            if '.m3u8' in response.url:
                return response.url
            
            response = requests.get(play_url, headers=headers, allow_redirects=True, timeout=10)
            if '.m3u8' in response.url:
                return response.url
            
            m3u8_match = re.search(r'(https?://[^\s"\']+?\.m3u8)', response.text)
            if m3u8_match:
                return m3u8_match.group(1)
        except:
            pass
        
        return play_url
    
    def download_single_segment(self, args):
        i, segment_url, temp_dir, headers = args
        
        max_retries = 5
        for retry in range(max_retries):
            try:
                segment_response = requests.get(segment_url, headers=headers, timeout=30)
                segment_response.raise_for_status()
                
                ts_file = temp_dir / f'segment_{i:05d}.ts'
                with open(ts_file, 'wb') as f:
                    f.write(segment_response.content)
                
                return (i, ts_file, True)
            except Exception as e:
                if retry < max_retries - 1:
                    self.safe_print(f'  片段 {i} 下载失败 (重试 {retry + 1}/{max_retries}): {e}')
                    import time
                    time.sleep(1)
                else:
                    self.safe_print(f'  片段 {i} 下载失败 (已重试 {max_retries} 次): {e}')
                    return (i, None, False)
    
    def download_m3u8_video(self, m3u8_url, output_path):
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://www.yhmg.cc/'
        }
        
        r = requests.get(m3u8_url, headers=headers)
        playlist = m3u8.loads(r.text, uri=m3u8_url)
        
        if playlist.is_variant:
            variant_uri = playlist.playlists[0].uri
            if not variant_uri.startswith('http'):
                variant_uri = urljoin(m3u8_url, variant_uri)
            r = requests.get(variant_uri, headers=headers)
            playlist = m3u8.loads(r.text, uri=variant_uri)
            m3u8_url = variant_uri
        
        total_segments = len(playlist.segments)
        downloaded = 0
        
        temp_dir = Path(output_path).parent / 'temp'
        temp_dir.mkdir(exist_ok=True)
        
        # 准备所有片段的下载信息
        all_segments = []
        for i, segment in enumerate(playlist.segments):
            segment_url = segment.uri
            if not segment_url.startswith('http'):
                segment_url = urljoin(m3u8_url, segment_url)
            all_segments.append((i, segment_url, temp_dir, headers))
        
        segment_results = {}
        lock = threading.Lock()
        
        # 最多重试整轮下载 2 次
        max_rounds = 2
        for round_num in range(max_rounds):
            # 找出未下载或下载失败的片段
            failed_tasks = []
            for seg_info in all_segments:
                i = seg_info[0]
                if i not in segment_results or not segment_results[i][1]:
                    failed_tasks.append(seg_info)
            
            if not failed_tasks:
                break  # 所有都下载成功了
            
            if round_num > 0:
                self.safe_print(f'  第 {round_num + 1} 轮重新下载 {len(failed_tasks)} 个失败片段...')
            
            # 下载当前需要的片段
            with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
                futures = {executor.submit(self.download_single_segment, task): task for task in failed_tasks}
                
                for future in as_completed(futures):
                    try:
                        i, ts_file, success = future.result()
                        segment_results[i] = (ts_file, success)
                        
                        with lock:
                            downloaded += 1
                            self.progress_signal.emit(downloaded, total_segments)
                    except Exception as e:
                        self.safe_print(f'  下载任务失败: {e}')
        
        # 检查是否所有都下载成功
        if len(segment_results) != total_segments or not all(result[1] for result in segment_results.values()):
            failed_count = sum(1 for r in segment_results.values() if not r[1])
            self.safe_print(f'  最终有 {failed_count}/{total_segments} 个片段下载失败')
            return False
        
        # 合并文件
        with open(output_path, 'wb') as outfile:
            for i in range(total_segments):
                ts_file, _ = segment_results[i]
                if ts_file and ts_file.exists():
                    with open(ts_file, 'rb') as infile:
                        outfile.write(infile.read())
                    ts_file.unlink()
        
        # 安全删除临时目录
        if temp_dir.exists():
            try:
                import shutil
                shutil.rmtree(temp_dir)
            except Exception:
                try:
                    # 如果shutil.rmtree失败，尝试逐个删除文件
                    for item in temp_dir.iterdir():
                        if item.is_file():
                            try:
                                item.unlink()
                            except:
                                pass
                    # 再次尝试删除目录
                    try:
                        temp_dir.rmdir()
                    except:
                        pass
                except Exception:
                    pass
        
        return True
    
    def run(self):
        try:
            self.safe_print('正在获取视频信息...')
            title, all_episodes = self.get_video_info(self.url)
            self.safe_print(f'视频名称: {title}')
            self.safe_print(f'共找到 {len(all_episodes)} 集')
            
            save_dir = Path(self.save_dir) / self.sanitize_filename(title)
            save_dir.mkdir(exist_ok=True)
            
            total_episodes = len(self.episodes)
            completed_count = 0
            
            # 发送初始整体进度 (0 / total)
            self.overall_progress_signal.emit(0, total_episodes)
            
            for idx, episode in enumerate(self.episodes, 1):
                if not self._is_running:
                    self.safe_print('下载已停止')
                    self.finished_signal.emit(False, '下载已停止')
                    return
                
                ep_name = self.sanitize_filename(episode['name'])
                output_path = save_dir / f'{ep_name}.ts'
                
                if output_path.exists():
                    self.safe_print(f'[{idx}/{total_episodes}] {episode["name"]} 已存在，跳过')
                    completed_count += 1
                    self.overall_progress_signal.emit(completed_count, total_episodes)
                    self.episode_finished_signal.emit(episode['name'], True)
                    continue
                
                self.safe_print(f'\n[{idx}/{total_episodes}] 正在获取 {episode["name"]} 的播放地址...')
                play_url = self.get_play_url(episode['url'])
                
                if not play_url:
                    self.safe_print(f'  无法获取播放地址，跳过')
                    completed_count += 1
                    self.overall_progress_signal.emit(completed_count, total_episodes)
                    self.episode_finished_signal.emit(episode['name'], False)
                    continue
                
                self.safe_print(f'  正在下载 {episode["name"]}...')
                
                try:
                    success = self.download_m3u8_video(play_url, str(output_path))
                    completed_count += 1
                    self.overall_progress_signal.emit(completed_count, total_episodes)
                    if success:
                        self.safe_print(f'  ✓ {episode["name"]} 下载完成!')
                        self.episode_finished_signal.emit(episode['name'], True)
                    else:
                        self.safe_print(f'  ✗ {episode["name"]} 下载失败')
                        self.episode_finished_signal.emit(episode['name'], False)
                except Exception as e:
                    self.safe_print(f'  下载异常: {e}')
                    completed_count += 1
                    self.overall_progress_signal.emit(completed_count, total_episodes)
                    self.episode_finished_signal.emit(episode['name'], False)
            
            self.safe_print('\n全部任务完成!')
            self.finished_signal.emit(True, '下载完成')
            
        except Exception as e:
            self.safe_print(f'错误: {e}')
            import traceback
            self.safe_print(traceback.format_exc())
            self.finished_signal.emit(False, str(e))


class VideoDownloaderGUI(QMainWindow):
    def __init__(self):
        super().__init__()
        self.all_episodes = []
        self.worker = None
        self.worker_thread = None
        self.init_ui()
    
    def init_ui(self):
        self.setWindowTitle('视频下载器 - Video Downloader')
        self.setMinimumSize(900, 700)
        
        # 设置应用图标
        self.set_app_icon()
        
        self.apply_theme()
        
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        
        main_layout = QVBoxLayout(central_widget)
        main_layout.setSpacing(15)
        main_layout.setContentsMargins(20, 20, 20, 20)
        
        title_label = QLabel('🎬 视频下载器')
        title_font = QFont('Arial', 20, QFont.Bold)
        title_label.setFont(title_font)
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setStyleSheet('color: #00ff88; padding: 10px;')
        main_layout.addWidget(title_label)
        
        url_group = QGroupBox('视频链接')
        url_layout = QHBoxLayout()
        
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText('请输入视频链接...')
        self.url_input.setStyleSheet('''
            QLineEdit {
                background-color: #1e1e2e;
                border: 2px solid #44475a;
                border-radius: 8px;
                padding: 10px;
                color: #f8f8f2;
                font-size: 14px;
            }
            QLineEdit:focus {
                border: 2px solid #00ff88;
            }
        ''')
        
        self.fetch_button = QPushButton('获取信息')
        self.fetch_button.setStyleSheet('''
            QPushButton {
                background-color: #00ff88;
                color: #1e1e2e;
                border: none;
                border-radius: 8px;
                padding: 10px 25px;
                font-size: 14px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #00cc6a;
            }
            QPushButton:pressed {
                background-color: #009950;
            }
        ''')
        self.fetch_button.clicked.connect(self.fetch_video_info)
        
        url_layout.addWidget(self.url_input, 8)
        url_layout.addWidget(self.fetch_button, 2)
        url_group.setLayout(url_layout)
        main_layout.addWidget(url_group)
        
        self.video_title_label = QLabel('等待输入链接...')
        self.video_title_label.setStyleSheet('color: #bd93f9; font-size: 16px; font-weight: bold; padding: 5px;')
        main_layout.addWidget(self.video_title_label)
        
        settings_group = QGroupBox('下载设置')
        settings_layout = QGridLayout()
        
        settings_layout.addWidget(QLabel('线程数:'), 0, 0)
        self.thread_spinbox = QSpinBox()
        self.thread_spinbox.setRange(1, 50)
        self.thread_spinbox.setValue(10)
        self.thread_spinbox.setStyleSheet('''
            QSpinBox {
                background-color: #1e1e2e;
                border: 2px solid #44475a;
                border-radius: 5px;
                padding: 5px;
                color: #f8f8f2;
            }
        ''')
        settings_layout.addWidget(self.thread_spinbox, 0, 1)
        
        settings_layout.addWidget(QLabel('保存路径:'), 0, 2)
        self.path_input = QLineEdit()
        self.path_input.setText(str(Path.cwd()))
        self.path_input.setStyleSheet('''
            QLineEdit {
                background-color: #1e1e2e;
                border: 2px solid #44475a;
                border-radius: 5px;
                padding: 5px;
                color: #f8f8f2;
            }
        ''')
        settings_layout.addWidget(self.path_input, 0, 3)
        
        settings_group.setLayout(settings_layout)
        main_layout.addWidget(settings_group)
        
        episodes_group = QGroupBox('选择集数')
        episodes_layout = QVBoxLayout()
        
        select_layout = QHBoxLayout()
        self.select_all_button = QPushButton('全选')
        self.select_all_button.clicked.connect(self.select_all)
        self.deselect_all_button = QPushButton('取消全选')
        self.deselect_all_button.clicked.connect(self.deselect_all)
        
        for btn in [self.select_all_button, self.deselect_all_button]:
            btn.setStyleSheet('''
                QPushButton {
                    background-color: #44475a;
                    color: #f8f8f2;
                    border: none;
                    border-radius: 5px;
                    padding: 8px 15px;
                }
                QPushButton:hover {
                    background-color: #6272a4;
                }
            ''')
        
        select_layout.addWidget(self.select_all_button)
        select_layout.addWidget(self.deselect_all_button)
        select_layout.addStretch()
        episodes_layout.addLayout(select_layout)
        
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet('''
            QScrollArea {
                border: 2px solid #44475a;
                border-radius: 8px;
                background-color: #1e1e2e;
            }
        ''')
        
        self.episodes_widget = QWidget()
        self.episodes_widget.setStyleSheet('''
            QWidget {
                background-color: #1e1e2e;
            }
        ''')
        self.episodes_layout = QVBoxLayout(self.episodes_widget)
        scroll.setWidget(self.episodes_widget)
        scroll.setMinimumHeight(400)
        episodes_layout.addWidget(scroll)
        
        episodes_group.setLayout(episodes_layout)
        main_layout.addWidget(episodes_group, stretch=1)
        
        progress_group = QGroupBox('下载进度')
        progress_layout = QVBoxLayout()
        
        # 整体进度条
        overall_label = QLabel('📊 整体进度：')
        overall_label.setStyleSheet('color: #bd93f9; font-size: 13px;')
        progress_layout.addWidget(overall_label)
        
        self.overall_progress = QProgressBar()
        self.overall_progress.setStyleSheet('''
            QProgressBar {
                border: 2px solid #44475a;
                border-radius: 5px;
                text-align: center;
                background-color: #1e1e2e;
                color: #f8f8f2;
                height: 28px;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(spread:pad, x1:0, y1:0, x2:1, y2:0, 
                    stop:0 #bd93f9, stop:1 #ff79c6);
                border-radius: 3px;
            }
        ''')
        progress_layout.addWidget(self.overall_progress)
        
        # 当前视频进度条
        current_label = QLabel('🎬 当前视频：')
        current_label.setStyleSheet('color: #8be9fd; font-size: 13px; margin-top: 10px;')
        progress_layout.addWidget(current_label)
        
        self.current_progress = QProgressBar()
        self.current_progress.setStyleSheet('''
            QProgressBar {
                border: 2px solid #44475a;
                border-radius: 5px;
                text-align: center;
                background-color: #1e1e2e;
                color: #f8f8f2;
                height: 25px;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(spread:pad, x1:0, y1:0, x2:1, y2:0, 
                    stop:0 #00ff88, stop:1 #00cc6a);
                border-radius: 3px;
            }
        ''')
        progress_layout.addWidget(self.current_progress)
        
        self.current_episode_label = QLabel('等待开始...')
        self.current_episode_label.setStyleSheet('color: #8be9fd; font-size: 14px;')
        progress_layout.addWidget(self.current_episode_label)
        
        progress_group.setLayout(progress_layout)
        main_layout.addWidget(progress_group)
        
        log_group = QGroupBox('下载日志')
        log_layout = QVBoxLayout()
        
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setMaximumHeight(150)
        self.log_output.setStyleSheet('''
            QTextEdit {
                background-color: #1e1e2e;
                border: 2px solid #44475a;
                border-radius: 8px;
                color: #f8f8f2;
                font-family: Consolas, Monaco, monospace;
                font-size: 12px;
                padding: 8px;
            }
        ''')
        log_layout.addWidget(self.log_output)
        
        log_group.setLayout(log_layout)
        main_layout.addWidget(log_group)
        
        button_layout = QHBoxLayout()
        
        self.start_button = QPushButton('🚀 开始下载')
        self.start_button.setMinimumHeight(45)
        self.start_button.setStyleSheet('''
            QPushButton {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, 
                    stop:0 #00ff88, stop:1 #00cc6a);
                color: #1e1e2e;
                border: none;
                border-radius: 10px;
                padding: 12px 30px;
                font-size: 16px;
                font-weight: bold;
            }
            QPushButton:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, 
                    stop:0 #00ffaa, stop:1 #00dd88);
            }
            QPushButton:pressed {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, 
                    stop:0 #00cc6a, stop:1 #009950);
            }
        ''')
        self.start_button.clicked.connect(self.start_download)
        
        self.stop_button = QPushButton('⏹️ 停止下载')
        self.stop_button.setMinimumHeight(45)
        self.stop_button.setEnabled(False)
        self.stop_button.setStyleSheet('''
            QPushButton {
                background-color: #ff5555;
                color: #f8f8f2;
                border: none;
                border-radius: 10px;
                padding: 12px 30px;
                font-size: 16px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #ff6666;
            }
            QPushButton:pressed {
                background-color: #cc4444;
            }
        ''')
        self.stop_button.clicked.connect(self.stop_download)
        
        button_layout.addWidget(self.start_button)
        button_layout.addWidget(self.stop_button)
        main_layout.addLayout(button_layout)
    
    def set_app_icon(self):
        """设置应用图标"""
        import os
        from PySide6.QtGui import QIcon
        
        # 尝试加载图标文件
        icon_file = os.path.join(os.path.dirname(__file__), 'icon.png')
        if os.path.exists(icon_file):
            self.setWindowIcon(QIcon(icon_file))
            return
        
        # 如果没有图标文件，尝试使用ICO
        ico_file = os.path.join(os.path.dirname(__file__), 'icon.ico')
        if os.path.exists(ico_file):
            self.setWindowIcon(QIcon(ico_file))
            return
        
        # 如果没有图标文件，创建一个简单的图标
        try:
            from PySide6.QtGui import QPainter, QColor, QPixmap, QPainterPath
            from PySide6.QtCore import Qt
            
            # 创建一个简单的图标
            pixmap = QPixmap(64, 64)
            pixmap.fill(QColor('#282a36'))
            painter = QPainter(pixmap)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            
            # 画一个下载箭头
            painter.setBrush(QColor('#00ff88'))
            painter.setPen(Qt.PenStyle.NoPen)
            
            # 箭头柄
            painter.drawRect(27, 20, 10, 30)
            # 箭头三角形
            path = QPainterPath()
            path.moveTo(32, 50)
            path.lineTo(22, 38)
            path.lineTo(42, 38)
            path.closeSubpath()
            painter.drawPath(path)
            
            painter.end()
            self.setWindowIcon(QIcon(pixmap))
        except Exception as e:
            pass  # 如果都失败了，使用默认图标
    
    def apply_theme(self):
        palette = QPalette()
        palette.setColor(QPalette.Window, QColor('#282a36'))
        palette.setColor(QPalette.WindowText, QColor('#f8f8f2'))
        palette.setColor(QPalette.Base, QColor('#1e1e2e'))
        palette.setColor(QPalette.AlternateBase, QColor('#44475a'))
        palette.setColor(QPalette.ToolTipBase, QColor('#1e1e2e'))
        palette.setColor(QPalette.ToolTipText, QColor('#f8f8f2'))
        palette.setColor(QPalette.Text, QColor('#f8f8f2'))
        palette.setColor(QPalette.Button, QColor('#44475a'))
        palette.setColor(QPalette.ButtonText, QColor('#f8f8f2'))
        palette.setColor(QPalette.BrightText, QColor('#ff5555'))
        palette.setColor(QPalette.Link, QColor('#8be9fd'))
        palette.setColor(QPalette.Highlight, QColor('#00ff88'))
        palette.setColor(QPalette.HighlightedText, QColor('#1e1e2e'))
        self.setPalette(palette)
    
    def fetch_video_info(self):
        url = self.url_input.text().strip()
        if not url:
            self.append_log('请输入视频链接')
            return
        
        self.append_log('正在获取视频信息...')
        
        try:
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
            }
            response = requests.get(url, headers=headers)
            response.encoding = 'utf-8'
            soup = BeautifulSoup(response.text, 'html.parser')
            
            title = soup.find('h1')
            if title:
                title = title.text.strip()
            else:
                h1_tags = soup.find_all('h1')
                if h1_tags:
                    title = h1_tags[0].text.strip()
                else:
                    title = 'video'
            
            self.video_title_label.setText(f'🎯 {title}')
            self.all_episodes = []
            
            playline_section = soup.find('h4', string=re.compile('播放线路'))
            if playline_section:
                parent = playline_section.parent
                links = parent.find_all('a')
                for link in links:
                    episode_name = link.text.strip()
                    if episode_name and not episode_name.startswith('http'):
                        href = link.get('href')
                        if href:
                            full_url = urljoin(url, href)
                            self.all_episodes.append({
                                'name': episode_name,
                                'url': full_url
                            })
            
            if not self.all_episodes:
                all_links = soup.find_all('a')
                for link in all_links:
                    episode_name = link.text.strip()
                    if episode_name and re.match(r'^\s*第\s*\d+\s*集\s*$', episode_name):
                        href = link.get('href')
                        if href and '/p/' in href:
                            full_url = urljoin(url, href)
                            if not any(ep['url'] == full_url for ep in self.all_episodes):
                                self.all_episodes.append({
                                    'name': episode_name,
                                    'url': full_url
                                })
            
            self.display_episodes()
            self.append_log(f'成功获取 {len(self.all_episodes)} 集')
            
        except Exception as e:
            self.append_log(f'获取信息失败: {e}')
    
    def display_episodes(self):
        for i in reversed(range(self.episodes_layout.count())):
            self.episodes_layout.itemAt(i).widget().setParent(None)
        
        for idx, episode in enumerate(self.all_episodes, 1):
            checkbox = QCheckBox(f'{idx}. {episode["name"]}')
            checkbox.setChecked(True)
            checkbox.setStyleSheet('''
                QCheckBox {
                    color: #f8f8f2;
                    font-size: 13px;
                    padding: 5px;
                    spacing: 8px;
                }
                QCheckBox::indicator {
                    width: 18px;
                    height: 18px;
                    border: 2px solid #44475a;
                    border-radius: 4px;
                    background-color: #1e1e2e;
                }
                QCheckBox::indicator:checked {
                    background-color: #00ff88;
                    border-color: #00ff88;
                }
            ''')
            self.episodes_layout.addWidget(checkbox)
        
        self.episodes_layout.addStretch()
    
    def select_all(self):
        for i in range(self.episodes_layout.count()):
            widget = self.episodes_layout.itemAt(i).widget()
            if isinstance(widget, QCheckBox):
                widget.setChecked(True)
    
    def deselect_all(self):
        for i in range(self.episodes_layout.count()):
            widget = self.episodes_layout.itemAt(i).widget()
            if isinstance(widget, QCheckBox):
                widget.setChecked(False)
    
    def get_selected_episodes(self):
        selected = []
        for i in range(self.episodes_layout.count()):
            widget = self.episodes_layout.itemAt(i).widget()
            if isinstance(widget, QCheckBox) and widget.isChecked():
                idx = int(widget.text().split('.')[0]) - 1
                if 0 <= idx < len(self.all_episodes):
                    selected.append(self.all_episodes[idx])
        return selected
    
    def append_log(self, text):
        self.log_output.append(text)
        self.log_output.verticalScrollBar().setValue(
            self.log_output.verticalScrollBar().maximum()
        )
    
    def start_download(self):
        if not self.all_episodes:
            self.append_log('请先获取视频信息')
            return
        
        selected_episodes = self.get_selected_episodes()
        if not selected_episodes:
            self.append_log('请选择要下载的集数')
            return
        
        url = self.url_input.text().strip()
        save_dir = self.path_input.text().strip()
        max_workers = self.thread_spinbox.value()
        
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.fetch_button.setEnabled(False)
        
        self.worker = DownloadWorker(url, save_dir, selected_episodes, max_workers)
        self.worker_thread = QThread()
        self.worker.moveToThread(self.worker_thread)
        
        self.worker.log_signal.connect(self.append_log)
        self.worker.progress_signal.connect(self.update_progress)
        self.worker.overall_progress_signal.connect(self.update_overall_progress)
        self.worker.episode_finished_signal.connect(self.on_episode_finished)
        self.worker.finished_signal.connect(self.on_download_finished)
        self.worker_thread.started.connect(self.worker.run)
        
        self.worker_thread.start()
        self.total_episodes = len(selected_episodes)
        self.current_episode_idx = 0
        
        # 重置进度条
        self.overall_progress.setValue(0)
        self.current_progress.setValue(0)
        self.overall_progress.setFormat('0/0 (0%)')
        self.current_progress.setFormat('等待开始...')
    
    def update_progress(self, current, total):
        percentage = int((current / total) * 100)
        self.current_progress.setValue(percentage)
        self.current_progress.setFormat(f'{current}/{total} ({percentage}%)')
    
    def update_overall_progress(self, current, total):
        if total > 0:
            percentage = int((current / total) * 100)
            self.overall_progress.setValue(percentage)
            self.overall_progress.setFormat(f'{current}/{total} ({percentage}%)')
    
    def on_episode_finished(self, episode_name, success):
        self.current_episode_label.setText(f'已完成: {episode_name}')
    
    def on_download_finished(self, success, message):
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.fetch_button.setEnabled(True)
        if success:
            self.overall_progress.setValue(100)
            self.overall_progress.setFormat('完成!')
        self.current_episode_label.setText(message)
    
    def stop_download(self):
        if self.worker:
            self.worker.stop()
        self.append_log('正在停止...')


def main():
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    
    window = VideoDownloaderGUI()
    window.show()
    
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
