#!/usr/bin/env python3
"""
C64U-VideoStream - Stream video to Ultimate 64 via DMA

Supports multiple C64 screen modes:
  --mono       Hi-res monochrome (320x200, 2 colors, fastest)
  --hires      Hi-res color (320x200, 2 colors per cell)
  --multicolor Multicolor bitmap (160x200, 4 colors per cell)

Author: Garland Glessner <gglessner@gmail.com>
License: GNU General Public License v3.0
"""

import sys
import time
import signal
import requests
import numpy as np
from PIL import Image

try:
    import cv2
except ImportError:
    print("Error: OpenCV required. pip install opencv-python")
    sys.exit(1)

# Try to import numba for JIT acceleration
try:
    from numba import jit
    HAS_NUMBA = True
except ImportError:
    HAS_NUMBA = False
    # Dummy decorator
    def jit(*args, **kwargs):
        def decorator(func):
            return func
        return decorator

BITMAP_ADDR = 0x2000
SCREEN_ADDR = 0x0400
COLOR_RAM = 0xD800
VIC_BASE = 0xD000

running = True

# C64 color palette (RGB)
C64_PALETTE = np.array([
    [0, 0, 0], [255, 255, 255], [136, 57, 50], [103, 182, 189],
    [139, 63, 150], [85, 160, 73], [64, 49, 141], [191, 206, 114],
    [139, 84, 41], [87, 66, 0], [184, 105, 98], [80, 80, 80],
    [120, 120, 120], [148, 224, 137], [120, 105, 196], [159, 159, 159],
], dtype=np.float32)


class Ultimate64API:
    def __init__(self, ip):
        self.base_url = f"http://{ip}"
    
    def pause(self):
        try:
            return requests.put(f"{self.base_url}/v1/machine:pause", timeout=5).status_code == 200
        except:
            return False
    
    def resume(self):
        try:
            return requests.put(f"{self.base_url}/v1/machine:resume", timeout=5).status_code == 200
        except:
            return False
    
    def write_memory(self, addr, data):
        try:
            r = requests.post(
                f"{self.base_url}/v1/machine:writemem",
                params={"address": f"{addr:X}"},
                data=data,
                headers={"Content-Type": "application/octet-stream"},
                timeout=10
            )
            return r.status_code == 200
        except:
            return False
    
    def read_memory(self, addr, length):
        try:
            r = requests.get(
                f"{self.base_url}/v1/machine:readmem",
                params={"address": f"{addr:X}", "length": str(length)},
                timeout=5
            )
            return r.content if r.status_code == 200 else None
        except:
            return None


# ============ OPTIMIZED MONO MODE ============

@jit(nopython=True, cache=True)
def _dither_mono_numba(gray):
    """Numba-accelerated Floyd-Steinberg dithering"""
    h, w = gray.shape
    for y in range(h):
        for x in range(w):
            old = gray[y, x]
            new = 255.0 if old > 127 else 0.0
            gray[y, x] = new
            err = old - new
            if x + 1 < w:
                gray[y, x + 1] += err * 0.4375
            if y + 1 < h:
                if x > 0:
                    gray[y + 1, x - 1] += err * 0.1875
                gray[y + 1, x] += err * 0.3125
                if x + 1 < w:
                    gray[y + 1, x + 1] += err * 0.0625
    return gray


@jit(nopython=True, cache=True)
def _pack_mono_bitmap_numba(gray):
    """Numba-accelerated bitmap packing"""
    bitmap = np.zeros(8000, dtype=np.uint8)
    for row in range(25):
        for col in range(40):
            for cy in range(8):
                byte_val = 0
                for cx in range(8):
                    if gray[row * 8 + cy, col * 8 + cx] > 127:
                        byte_val |= (0x80 >> cx)
                bitmap[row * 320 + col * 8 + cy] = byte_val
    return bitmap


def convert_mono(frame):
    """Convert to hi-res mono with Floyd-Steinberg dithering"""
    img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    img = img.resize((320, 200), Image.LANCZOS)
    gray = np.array(img.convert('L'), dtype=np.float32)
    
    if HAS_NUMBA:
        gray = _dither_mono_numba(gray)
        bitmap = _pack_mono_bitmap_numba(gray)
    else:
        # Fallback without numba
        for y in range(200):
            for x in range(320):
                old = gray[y, x]
                new = 255.0 if old > 127 else 0.0
                gray[y, x] = new
                err = old - new
                if x + 1 < 320:
                    gray[y, x + 1] += err * 0.4375
                if y + 1 < 200:
                    if x > 0:
                        gray[y + 1, x - 1] += err * 0.1875
                    gray[y + 1, x] += err * 0.3125
                    if x + 1 < 320:
                        gray[y + 1, x + 1] += err * 0.0625
        
        bitmap = np.zeros(8000, dtype=np.uint8)
        for row in range(25):
            for col in range(40):
                for cy in range(8):
                    byte_val = 0
                    for cx in range(8):
                        if gray[row * 8 + cy, col * 8 + cx] > 127:
                            byte_val |= (0x80 >> cx)
                    bitmap[row * 320 + col * 8 + cy] = byte_val
    
    return bytes(bitmap), None, None


def setup_mono(api):
    """Set up mono hi-res mode"""
    api.write_memory(0xDD00, bytes([0x03]))
    api.write_memory(VIC_BASE + 0x11, bytes([0x3B]))
    api.write_memory(VIC_BASE + 0x16, bytes([0x08]))
    api.write_memory(VIC_BASE + 0x18, bytes([0x18]))
    api.write_memory(VIC_BASE + 0x20, bytes([0x00]))
    api.write_memory(VIC_BASE + 0x21, bytes([0x00]))
    api.write_memory(SCREEN_ADDR, bytes([0x10] * 1000))


# ============ OPTIMIZED HI-RES COLOR MODE ============

def convert_hires(frame):
    """Convert to hi-res color (2 colors per cell) - optimized"""
    img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    img = img.resize((320, 200), Image.LANCZOS)
    pixels = np.array(img, dtype=np.float32)
    
    bitmap = np.zeros(8000, dtype=np.uint8)
    screen = np.zeros(1000, dtype=np.uint8)
    
    # Process all cells
    for row in range(25):
        for col in range(40):
            y0, x0 = row * 8, col * 8
            block = pixels[y0:y0+8, x0:x0+8].reshape(-1, 3)
            
            # Vectorized: find closest palette color for each pixel
            dists = np.sum((block[:, np.newaxis, :] - C64_PALETTE[np.newaxis, :, :]) ** 2, axis=2)
            closest = np.argmin(dists, axis=1)
            
            # Count and find top 2 colors
            counts = np.bincount(closest, minlength=16)
            top2 = np.argsort(counts)[-2:]
            c1, c2 = int(min(top2)), int(max(top2))
            
            screen[row * 40 + col] = (c2 << 4) | c1
            
            # Get RGB values for chosen colors
            col1, col2 = C64_PALETTE[c1], C64_PALETTE[c2]
            
            # Vectorized: determine which color is closer for each pixel
            d1 = np.sum((block - col1) ** 2, axis=1)
            d2 = np.sum((block - col2) ** 2, axis=1)
            use_c2 = (d2 < d1).reshape(8, 8)
            
            # Pack bytes
            for cy in range(8):
                byte_val = 0
                for cx in range(8):
                    if use_c2[cy, cx]:
                        byte_val |= (0x80 >> cx)
                bitmap[row * 320 + col * 8 + cy] = byte_val
    
    return bytes(bitmap), bytes(screen), None


def setup_hires(api):
    """Set up hi-res color mode"""
    api.write_memory(0xDD00, bytes([0x03]))
    api.write_memory(VIC_BASE + 0x11, bytes([0x3B]))
    api.write_memory(VIC_BASE + 0x16, bytes([0x08]))
    api.write_memory(VIC_BASE + 0x18, bytes([0x18]))
    api.write_memory(VIC_BASE + 0x20, bytes([0x00]))
    api.write_memory(VIC_BASE + 0x21, bytes([0x00]))


# ============ OPTIMIZED MULTICOLOR MODE ============

def convert_multicolor(frame):
    """Convert to multicolor (4 colors per cell, 160x200) - optimized"""
    img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    img = img.resize((160, 200), Image.LANCZOS)
    pixels = np.array(img, dtype=np.float32)
    
    bitmap = np.zeros(8000, dtype=np.uint8)
    screen = np.zeros(1000, dtype=np.uint8)
    color = np.zeros(1000, dtype=np.uint8)
    
    bg_rgb = C64_PALETTE[0]
    
    for row in range(25):
        for col in range(40):
            y0, x0 = row * 8, col * 4
            block = pixels[y0:y0+8, x0:x0+4].reshape(-1, 3)
            
            # Vectorized: find closest palette color for each pixel
            dists = np.sum((block[:, np.newaxis, :] - C64_PALETTE[np.newaxis, :, :]) ** 2, axis=2)
            closest = np.argmin(dists, axis=1)
            
            # Count colors (exclude background)
            counts = np.bincount(closest, minlength=16)
            counts[0] = 0
            top3 = np.argsort(counts)[-3:]
            
            c1 = int(top3[2]) if counts[top3[2]] > 0 else 1
            c2 = int(top3[1]) if counts[top3[1]] > 0 else 1
            c3 = int(top3[0]) if counts[top3[0]] > 0 else 1
            
            screen[row * 40 + col] = (c1 << 4) | c2
            color[row * 40 + col] = c3
            
            # Build color array for this cell
            colors = np.array([bg_rgb, C64_PALETTE[c1], C64_PALETTE[c2], C64_PALETTE[c3]])
            
            # Vectorized: find closest of 4 colors for each pixel
            cell_dists = np.sum((block[:, np.newaxis, :] - colors[np.newaxis, :, :]) ** 2, axis=2)
            best_idx = np.argmin(cell_dists, axis=1).reshape(8, 4)
            
            # Pack bytes (2 bits per pixel)
            for cy in range(8):
                byte_val = 0
                for cx in range(4):
                    byte_val |= (best_idx[cy, cx] << (6 - cx * 2))
                bitmap[row * 320 + col * 8 + cy] = byte_val
    
    return bytes(bitmap), bytes(screen), bytes(color)


def setup_multicolor(api):
    """Set up multicolor bitmap mode"""
    api.write_memory(0xDD00, bytes([0x03]))
    api.write_memory(VIC_BASE + 0x11, bytes([0x3B]))
    api.write_memory(VIC_BASE + 0x16, bytes([0x18]))
    api.write_memory(VIC_BASE + 0x18, bytes([0x18]))
    api.write_memory(VIC_BASE + 0x20, bytes([0x00]))
    api.write_memory(VIC_BASE + 0x21, bytes([0x00]))


# ============ MAIN ============

def backup_state(api):
    return {
        'vic': api.read_memory(VIC_BASE, 0x30),
        'cia2': api.read_memory(0xDD00, 1),
        'screen': api.read_memory(SCREEN_ADDR, 1000),
        'color': api.read_memory(COLOR_RAM, 1000),
        'bitmap': api.read_memory(BITMAP_ADDR, 8000),
    }


def restore_state(api, state):
    for k, a in [('vic', VIC_BASE), ('cia2', 0xDD00), ('screen', SCREEN_ADDR),
                 ('color', COLOR_RAM), ('bitmap', BITMAP_ADDR)]:
        if state.get(k):
            api.write_memory(a, state[k])


def signal_handler(sig, frame):
    global running
    print("\nStopping...")
    running = False


def print_help():
    print("C64U-VideoStream - Stream video to Ultimate 64")
    print()
    print("Usage: python C64U-VideoStream.py <U64_IP> <video> [options]")
    print()
    print("Modes (pick one):")
    print("  --mono         Hi-res mono (320x200, B&W, fastest)")
    print("  --hires        Hi-res color (320x200, 2 colors/cell) [default]")
    print("  --multicolor   Multicolor (160x200, 4 colors/cell)")
    print()
    print("Options:")
    print("  --fps=N        Frame rate (default: 2)")
    print("  --skip=N       Skip N seconds into video")
    print("  --frames=N     Stop after N frames (default: unlimited)")
    print("  --loop         Loop video continuously")
    print()
    print("Note: Ultimate 64 API limit is ~323 writes. Use --frames=300 for mono,")
    print("      --frames=150 for hires, --frames=100 for multicolor to stay safe.")
    print()
    print("Examples:")
    print("  python C64U-VideoStream.py 192.168.1.100 video.mp4 --mono --fps=5")
    print("  python C64U-VideoStream.py 192.168.1.100 video.mp4 --mono --frames=300")
    print("  python C64U-VideoStream.py 192.168.1.100 video.mp4 --multicolor --skip=60")


def main():
    global running
    
    if len(sys.argv) < 3 or "--help" in sys.argv or "-h" in sys.argv:
        print_help()
        sys.exit(0 if "--help" in sys.argv or "-h" in sys.argv else 1)
    
    ip = sys.argv[1]
    video = sys.argv[2]
    
    mode = "hires"
    fps = 2
    skip = 0
    max_frames = 0
    loop = False
    
    for arg in sys.argv[3:]:
        if arg == "--mono":
            mode = "mono"
        elif arg == "--hires":
            mode = "hires"
        elif arg == "--multicolor":
            mode = "multicolor"
        elif arg.startswith("--fps="):
            fps = float(arg.split("=")[1])
        elif arg.startswith("--skip="):
            skip = float(arg.split("=")[1])
        elif arg.startswith("--frames="):
            max_frames = int(arg.split("=")[1])
        elif arg == "--loop":
            loop = True
    
    # Select mode functions
    if mode == "mono":
        convert_fn = convert_mono
        setup_fn = setup_mono
        mode_name = "Hi-res Mono"
    elif mode == "multicolor":
        convert_fn = convert_multicolor
        setup_fn = setup_multicolor
        mode_name = "Multicolor"
    else:
        convert_fn = convert_hires
        setup_fn = setup_hires
        mode_name = "Hi-res Color"
    
    signal.signal(signal.SIGINT, signal_handler)
    
    # Show numba status
    if HAS_NUMBA:
        print("Numba JIT acceleration: enabled")
    
    api = Ultimate64API(ip)
    state = None
    
    try:
        print(f"Connecting to {ip}...")
        api.pause()
        time.sleep(0.2)
        
        print("Backing up state...")
        state = backup_state(api)
        
        print(f"Setting up {mode_name} mode...")
        setup_fn(api)
        
        print(f"Streaming {video} at {fps} fps (Ctrl+C to stop)")
        
        frame_time = 1.0 / fps
        
        while running:
            cap = cv2.VideoCapture(video)
            if not cap.isOpened():
                print(f"Error: Cannot open {video}")
                break
            
            video_fps = cap.get(cv2.CAP_PROP_FPS)
            frame_skip = max(1, int(video_fps / fps))
            
            if skip > 0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, int(skip * video_fps))
            
            frame_num = 0
            count = 0
            start = time.time()
            
            while running:
                ret, frame = cap.read()
                if not ret:
                    break
                
                frame_num += 1
                if frame_num % frame_skip != 0:
                    continue
                
                t0 = time.time()
                
                bitmap, screen, color = convert_fn(frame)
                
                # Write screen colors if present
                if screen:
                    if not api.write_memory(SCREEN_ADDR, screen):
                        print("\nScreen write failed!")
                        running = False
                        break
                
                # Write color RAM if present (multicolor)
                if color:
                    if not api.write_memory(COLOR_RAM, color):
                        print("\nColor write failed!")
                        running = False
                        break
                
                # Write bitmap
                if not api.write_memory(BITMAP_ADDR, bitmap):
                    print("\nBitmap write failed!")
                    running = False
                    break
                
                count += 1
                elapsed = time.time() - start
                actual_fps = count / elapsed if elapsed > 0 else 0
                conv_time = (time.time() - t0) * 1000
                
                print(f"\rFrame {count} | {actual_fps:.1f} fps | {conv_time:.0f}ms", end="")
                
                # Check frame limit
                if max_frames > 0 and count >= max_frames:
                    print(f"\nReached frame limit ({max_frames})")
                    running = False
                    break
                
                sleep = frame_time - (time.time() - t0)
                if sleep > 0:
                    time.sleep(sleep)
            
            cap.release()
            
            if not loop:
                break
            print("\nLooping...")
        
        print(f"\nStreamed {count} frames")
        
    finally:
        if state:
            print("Restoring state...")
            api.pause()
            time.sleep(0.1)
            restore_state(api, state)
            api.resume()
            print("Done!")


if __name__ == "__main__":
    main()
