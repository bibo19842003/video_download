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

def safe_print(text):
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode('gbk', errors='ignore').decode('gbk', errors='ignore'))

def sanitize_filename(filename):
    invalid_chars = r'[<>:"/\\|?*]'
    return re.sub(invalid_chars, '_', filename)

def get_video_info(url):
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
    # 方法1: 查找播放线路部分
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
    
    # 方法2: 如果没有找到播放线路，查找所有可能的剧集链接
    if not episodes:
        all_links = soup.find_all('a')
        for link in all_links:
            episode_name = link.text.strip()
            if episode_name and re.match(r'^\s*第\s*\d+\s*集\s*$', episode_name):
                href = link.get('href')
                if href and '/p/' in href:
                    full_url = urljoin(url, href)
                    # 避免重复
                    if not any(ep['url'] == full_url for ep in episodes):
                        episodes.append({
                            'name': episode_name,
                            'url': full_url
                        })
    
    return title, episodes

def get_play_url(episode_url):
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
                return resolve_play_url(play_url, headers)
        except:
            pass
    
    m3u8_match = re.search(r'(https?://[^\s"\']+?\.m3u8)', response.text)
    if m3u8_match:
        play_url = m3u8_match.group(1)
        return resolve_play_url(play_url, headers)
    
    return None

def resolve_play_url(play_url, headers):
    # 尝试从 URL 参数中提取真正的 m3u8 地址
    parsed = urlparse(play_url)
    if parsed.query:
        params = parse_qs(parsed.query)
        if 'url' in params:
            extracted = params['url'][0]
            if '.m3u8' in extracted:
                return extracted
    
    # 尝试跟随重定向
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

def download_single_segment(args):
    """下载单个视频片段的函数（多线程用）"""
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
                try:
                    safe_print(f'\nSegment {i} failed, retrying {retry + 1}/{max_retries}')
                except:
                    pass
                import time
                time.sleep(1)
            else:
                try:
                    safe_print(f'\nSegment {i} failed after {max_retries} retries')
                except:
                    pass
                return (i, None, False)

def download_m3u8_video(m3u8_url, output_path, max_workers=10):
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Referer': 'https://www.yhmg.cc/'
    }
    
    # 手动下载 m3u8 内容，避免 m3u8 库的 headers 问题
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
    lock = threading.Lock()
    
    temp_dir = Path(output_path).parent / 'temp'
    temp_dir.mkdir(exist_ok=True)
    
    # 准备所有片段的下载信息
    all_segments = []
    for i, segment in enumerate(playlist.segments):
        segment_url = segment.uri
        if not segment_url.startswith('http'):
            segment_url = urljoin(m3u8_url, segment_url)
        all_segments.append((i, segment_url, temp_dir, headers))
    
    # 使用线程池下载，支持整轮重试
    segment_results = {}
    max_rounds = 2  # 最多重试整轮下载 2 次
    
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
            try:
                safe_print(f'Retrying {len(failed_tasks)} failed segments (round {round_num + 1}/{max_rounds})')
            except:
                pass
        
        # 下载当前需要的片段
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(download_single_segment, task): task for task in failed_tasks}
            
            for future in as_completed(futures):
                try:
                    i, ts_file, success = future.result()
                    segment_results[i] = (ts_file, success)
                    
                    with lock:
                        downloaded += 1
                        try:
                            print(f'\rDownload: {downloaded}/{total_segments}', end='')
                        except:
                            pass
                except Exception as e:
                    try:
                        safe_print(f'\nDownload task failed: {e}')
                    except:
                        pass
    
    try:
        print()
    except:
        pass
    
    # 检查是否所有片段都下载成功
    if len(segment_results) != total_segments or not all(result[1] for result in segment_results.values()):
        failed_count = sum(1 for r in segment_results.values() if not r[1])
        safe_print(f'{failed_count}/{total_segments} segments failed')
        return False
    
    # 按顺序合并文件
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

def parse_episode_input(input_str, total_episodes):
    """解析用户输入的集数，支持范围输入 (如 82-90)"""
    selected_indices = []
    # 按逗号分隔
    parts = input_str.split(',')
    
    for part in parts:
        part = part.strip()
        if not part:
            continue
        
        # 检查是否是范围输入 (如 82-90)
        if '-' in part:
            try:
                start_str, end_str = part.split('-', 1)
                start = int(start_str.strip())
                end = int(end_str.strip())
                
                # 确保顺序正确
                if start > end:
                    start, end = end, start
                
                # 添加范围内的所有集数
                for ep_num in range(start, end + 1):
                    idx = ep_num - 1
                    if 0 <= idx < total_episodes:
                        selected_indices.append(idx)
            except:
                pass
        else:
            # 单个数字
            try:
                ep_num = int(part)
                idx = ep_num - 1
                if 0 <= idx < total_episodes:
                    selected_indices.append(idx)
            except:
                pass
    
    # 去重并排序
    return sorted(list(set(selected_indices)))

def main():
    url = input('请输入视频链接: ').strip()
    
    safe_print('正在获取视频信息...')
    title, episodes = get_video_info(url)
    
    safe_print(f'\n视频名称: {title}')
    
    if not episodes:
        safe_print('未找到集数列表')
        return
    
    safe_print(f'\n共找到 {len(episodes)} 集:')
    for i, ep in enumerate(episodes, 1):
        safe_print(f'{i}. {ep["name"]}')
    
    choice = input('\n请选择下载模式 (1: 下载全部, 2: 选择集数): ').strip()
    
    if choice == '2':
        ep_numbers = input('请输入要下载的集数 (支持范围，如 82-90,1,3,5): ').strip()
        selected_indices = parse_episode_input(ep_numbers, len(episodes))
        download_list = [episodes[i] for i in selected_indices]
        
        if not download_list:
            safe_print('未选择有效集数，退出')
            return
    else:
        download_list = episodes
    
    safe_title = sanitize_filename(title)
    save_dir = Path('.') / safe_title
    save_dir.mkdir(exist_ok=True)
    
    safe_print(f'\n视频将保存到: {save_dir.absolute()}')
    
    for i, episode in enumerate(download_list, 1):
        ep_name = sanitize_filename(episode['name'])
        output_path = save_dir / f'{ep_name}.ts'
        
        if output_path.exists():
            safe_print(f'\n[{i}/{len(download_list)}] {episode["name"]} 已存在，跳过')
            continue
        
        safe_print(f'\n[{i}/{len(download_list)}] 正在获取 {episode["name"]} 的播放地址...')
        play_url = get_play_url(episode['url'])
        
        if not play_url:
            safe_print(f'无法获取播放地址，跳过')
            continue
        
        safe_print(f'播放地址: {play_url}')
        safe_print(f'正在下载 {episode["name"]}...')
        
        try:
            success = download_m3u8_video(play_url, str(output_path))
            if success:
                safe_print(f'{episode["name"]} 下载完成!')
            else:
                safe_print(f'{episode["name"]} 下载失败')
        except Exception as e:
            safe_print(f'下载异常: {e}')
    
    safe_print('\n全部任务完成!')

if __name__ == '__main__':
    main()

