import socket
import pyaudio
import threading
import struct
import time
import queue
import wave
import os
import sys
import traceback

# OLED display imports (with fallback if unavailable)
try:
    from luma.core.interface.serial import i2c
    from luma.core.render import canvas
    from luma.oled.device import sh1106
    from PIL import ImageFont
    OLED_AVAILABLE = True
except ImportError:
    OLED_AVAILABLE = False
    print("⚠️  OLED libraries not installed. Display disabled.")

# GPIO import (assumed available)
import RPi.GPIO as GPIO

# Set environment variables for ALSA/PulseAudio compatibility
os.environ["PA_ALSA_PLUGHW"] = "1"
os.environ["PYAUDIO_ALSA_DEVICE"] = "default"

SERVER_IP = '192.168.100.10'  # Your Windows IP
PORT = 5000
CHUNK = 256
FORMAT = pyaudio.paInt16
CHANNELS = 1
RATE = 44100

# Protocol constants
AUDIO_TYPE = 1
CONTROL_TYPE = 2

# ----------------------------------------------------------------------
# Fixed RingtonePlayer with proper thread synchronisation
# ----------------------------------------------------------------------
class RingtonePlayer:
    def __init__(self, pyaudio_instance, audio_manager):
        self.ringtone_file = "ringing.wav"
        self.playing = False
        self.thread = None
        self.p = pyaudio_instance
        self.stream = None
        self.audio_manager = audio_manager
        self.lock = threading.RLock()  # Use RLock for reentrant locking
        self.stop_event = threading.Event()
        self.transition_lock = threading.Lock()  # Special lock for state transitions

    def start_ringing(self):
        with self.lock:
            if self.playing:
                return
            
            # Clear stop event
            self.stop_event.clear()
            
            # Acquire transition lock to prevent race conditions
            with self.transition_lock:
                # Properly close output stream with timeout
                self.audio_manager.close_output_stream()
                
                # Give time for audio system to settle
                time.sleep(0.3)
                
                self.playing = True
                self.thread = threading.Thread(target=self._play_loop, daemon=True)
                self.thread.start()
                print("🔔 Ringtone started...")

    def stop_ringing(self):
        with self.lock:
            if not self.playing:
                return
            
            print("🔔 Stopping ringtone...")
            
            # Signal thread to stop
            self.stop_event.set()
            self.playing = False
            
            # Wait for the ringtone thread to finish (with timeout)
            if self.thread and self.thread.is_alive():
                self.thread.join(timeout=2.0)
                self.thread = None
            
            # Acquire transition lock to safely handle stream cleanup
            with self.transition_lock:
                # Ensure stream is closed (thread should have already closed it)
                if self.stream:
                    try:
                        if hasattr(self.stream, 'is_active') and self.stream.is_active():
                            self.stream.stop_stream()
                        time.sleep(0.05)
                        self.stream.close()
                    except Exception as e:
                        print(f"Error closing ringtone stream: {e}")
                    finally:
                        self.stream = None
                
                # Give audio system time to release resources
                time.sleep(0.3)
                
                # Reopen the main output stream for the call
                self._reopen_output_with_retry()
                print("🔔 Ringtone stopped.")

    def _reopen_output_with_retry(self, max_retries=3):
        """Try to reopen output stream with retry logic"""
        for attempt in range(max_retries):
            try:
                success = self.audio_manager.reopen_output_stream()
                # Verify stream is working
                if success and self.audio_manager.output_stream:
                    # Test if stream is valid by checking is_active
                    try:
                        if hasattr(self.audio_manager.output_stream, 'is_active'):
                            self.audio_manager.output_stream.is_active()
                        return True
                    except:
                        pass
                time.sleep(0.2)
            except Exception as e:
                print(f"⚠️  Failed to reopen output stream (attempt {attempt+1}): {e}")
                time.sleep(0.3)
        return False

    def _play_loop(self):
        try:
            if not os.path.exists(self.ringtone_file):
                print(f"⚠️  Ringtone file '{self.ringtone_file}' not found. Using beep sound instead.")
                self._play_beep_loop()
                return

            while self.playing and not self.stop_event.is_set():
                try:
                    # Open WAV file with context manager
                    with wave.open(self.ringtone_file, 'rb') as wf:
                        # Get audio parameters
                        sample_width = wf.getsampwidth()
                        channels = wf.getnchannels()
                        framerate = wf.getframerate()
                        
                        # Map sample width to pyaudio format
                        audio_format = self._get_audio_format(sample_width)
                        
                        # Calculate optimal buffer size
                        buffer_frames = int(framerate * 0.1)  # 100ms buffer
                        
                        # Create new stream for this playback with transition lock
                        with self.transition_lock:
                            if self.stop_event.is_set():
                                break
                                
                            try:
                                self.stream = self.p.open(
                                    format=audio_format,
                                    channels=channels,
                                    rate=framerate,
                                    output=True,
                                    frames_per_buffer=buffer_frames
                                )
                            except Exception as e:
                                print(f"Failed to open ringtone stream: {e}")
                                time.sleep(0.5)
                                continue
                        
                        # Read and play chunks
                        data = wf.readframes(buffer_frames)
                        while data and self.playing and not self.stop_event.is_set():
                            try:
                                # Check if stream is still valid
                                if self.stream is None:
                                    break
                                self.stream.write(data)
                            except Exception as e:
                                print(f"Error writing to ringtone stream: {e}")
                                break
                            
                            # Read next chunk
                            data = wf.readframes(buffer_frames)
                            
                            # Small yield to allow other threads
                            time.sleep(0.001)
                        
                        # Properly close stream with transition lock
                        with self.transition_lock:
                            if self.stream:
                                try:
                                    if hasattr(self.stream, 'is_active') and self.stream.is_active():
                                        self.stream.stop_stream()
                                    if hasattr(self.stream, 'close'):
                                        self.stream.close()
                                except:
                                    pass
                                self.stream = None
                        
                        # If still playing and not stopped, wait before repeating
                        if self.playing and not self.stop_event.is_set():
                            time.sleep(0.1)
                
                except wave.Error as e:
                    print(f"Error reading WAV file: {e}")
                    time.sleep(1)
                except Exception as e:
                    print(f"Ringtone playback error: {e}")
                    time.sleep(1)
                    
        except Exception as e:
            print(f"Fatal ringtone error: {e}")
            traceback.print_exc()
        finally:
            with self.lock:
                self.playing = False
                self.stream = None
                # Ensure output stream is reopened
                time.sleep(0.3)
                self._reopen_output_with_retry()

    def _get_audio_format(self, sample_width):
        """Convert sample width to pyaudio format constant"""
        format_map = {
            1: pyaudio.paInt8,
            2: pyaudio.paInt16,
            3: pyaudio.paInt24,
            4: pyaudio.paFloat32
        }
        return format_map.get(sample_width, pyaudio.paInt16)

    def _play_beep_loop(self):
        """Fallback beep sound"""
        import sys
        beep_duration = 0.5
        silence_duration = 0.5
        
        while self.playing and not self.stop_event.is_set():
            try:
                # Use system beep
                sys.stdout.write('\a')
                sys.stdout.flush()
                
                # Wait with interruption check
                for _ in range(int(beep_duration * 10)):
                    if self.stop_event.is_set() or not self.playing:
                        break
                    time.sleep(0.1)
                
                # Silence period
                for _ in range(int(silence_duration * 10)):
                    if self.stop_event.is_set() or not self.playing:
                        break
                    time.sleep(0.1)
                    
            except Exception as e:
                print(f"Beep error: {e}")
                break
        
        # Reopen output stream
        time.sleep(0.3)
        self._reopen_output_with_retry()


# ----------------------------------------------------------------------
# Network helpers
# ----------------------------------------------------------------------
def recv_all(sock, n):
    data = bytearray()
    while len(data) < n:
        try:
            packet = sock.recv(n - len(data))
            if not packet:
                return None
            data.extend(packet)
        except:
            return None
    return bytes(data)

def send_frame(sock, typ, data):
    try:
        header = struct.pack('!BI', typ, len(data))
        sock.sendall(header + data)
        return True
    except:
        return False

def recv_frame(sock):
    header = recv_all(sock, 5)
    if not header:
        return None
    typ, length = struct.unpack('!BI', header)
    data = recv_all(sock, length)
    if data is None:
        return None
    return typ, data


# ----------------------------------------------------------------------
# Call state
# ----------------------------------------------------------------------
class CallState:
    def __init__(self):
        self.state = "idle"          # idle, calling, ringing, in_call
        self.muted = False           # microphone muted?
        self.lock = threading.RLock()  # Use RLock

    def set(self, new_state):
        with self.lock:
            self.state = new_state

    def get(self):
        with self.lock:
            return self.state


# ----------------------------------------------------------------------
# Fixed AudioManager with better stability and no segfaults
# ----------------------------------------------------------------------
class AudioManager:
    def __init__(self, pyaudio_instance):
        self.p = pyaudio_instance
        self.input_stream = None
        self.output_stream = None
        self.lock = threading.RLock()  # Use RLock
        self.init_streams()

    def init_streams(self):
        with self.lock:
            try:
                self.close()
                time.sleep(0.2)
                
                self.input_stream = self.p.open(
                    format=FORMAT,
                    channels=CHANNELS,
                    rate=RATE,
                    input=True,
                    output=False,
                    frames_per_buffer=CHUNK,
                    stream_callback=None
                )
                
                self.output_stream = self.p.open(
                    format=FORMAT,
                    channels=CHANNELS,
                    rate=RATE,
                    input=False,
                    output=True,
                    frames_per_buffer=CHUNK * 2,
                    stream_callback=None
                )
                
                # Verify streams are valid
                if self.input_stream:
                    self.input_stream.is_active()
                if self.output_stream:
                    self.output_stream.is_active()
                    
                return True
            except Exception as e:
                print(f"Audio stream init failed: {e}")
                traceback.print_exc()
                return False

    def close_output_stream(self):
        with self.lock:
            if self.output_stream:
                try:
                    # Check if stream exists and is valid
                    if hasattr(self.output_stream, 'is_active') and self.output_stream.is_active():
                        self.output_stream.stop_stream()
                    # Drain any pending data
                    time.sleep(0.05)
                    # Close stream
                    if hasattr(self.output_stream, 'close'):
                        self.output_stream.close()
                except Exception as e:
                    print(f"Error closing output stream: {e}")
                finally:
                    self.output_stream = None
                    # Force garbage collection of stream resources
                    time.sleep(0.1)

    def reopen_output_stream(self):
        with self.lock:
            if self.output_stream is None:
                max_retries = 3
                for attempt in range(max_retries):
                    try:
                        time.sleep(0.2)  # Give system time to settle
                        self.output_stream = self.p.open(
                            format=FORMAT,
                            channels=CHANNELS,
                            rate=RATE,
                            input=False,
                            output=True,
                            frames_per_buffer=CHUNK * 2,
                            stream_callback=None
                        )
                        # Verify stream is working
                        if self.output_stream and hasattr(self.output_stream, 'is_active'):
                            self.output_stream.is_active()
                            return True
                    except Exception as e:
                        print(f"Failed to reopen output stream (attempt {attempt+1}): {e}")
                        time.sleep(0.3)
                return False
            return True

    def write_output(self, data):
        with self.lock:
            if self.output_stream:
                try:
                    # Check if stream is still valid before writing
                    if hasattr(self.output_stream, 'is_active') and not self.output_stream.is_active():
                        return
                    self.output_stream.write(data)
                except Exception as e:
                    print(f"Error writing to output stream: {e}")

    def read_input(self):
        with self.lock:
            if self.input_stream:
                try:
                    # Check if stream is valid
                    if hasattr(self.input_stream, 'is_active') and not self.input_stream.is_active():
                        return None
                    return self.input_stream.read(CHUNK, exception_on_overflow=False)
                except Exception as e:
                    print(f"Error reading from input stream: {e}")
                    return None
            return None

    def close(self):
        with self.lock:
            # Close input stream
            if self.input_stream:
                try:
                    if hasattr(self.input_stream, 'is_active') and self.input_stream.is_active():
                        self.input_stream.stop_stream()
                    if hasattr(self.input_stream, 'close'):
                        self.input_stream.close()
                except:
                    pass
                self.input_stream = None
            
            # Close output stream
            if self.output_stream:
                try:
                    if hasattr(self.output_stream, 'is_active') and self.output_stream.is_active():
                        self.output_stream.stop_stream()
                    if hasattr(self.output_stream, 'close'):
                        self.output_stream.close()
                except:
                    pass
                self.output_stream = None
            
            time.sleep(0.1)


# ----------------------------------------------------------------------
# DisplayController (OLED)
# ----------------------------------------------------------------------
class DisplayController:
    def __init__(self):
        self.device = None
        self.lock = threading.RLock()
        self.font = None
        if not OLED_AVAILABLE:
            return
        try:
            serial = i2c(port=1, address=0x3C)
            self.device = sh1106(serial)
            # Try to load a nice font, fall back to default
            try:
                self.font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 14)
            except:
                self.font = ImageFont.load_default()
            print("✅ OLED display initialized")
        except Exception as e:
            print(f"⚠️ OLED display not available: {e}")
            self.device = None

    def update(self, state_str, muted):
        if self.device is None:
            return
        with self.lock:
            try:
                with canvas(self.device) as draw:
                    draw.text((5, 5), f"Status: {state_str.upper()}", fill="white", font=self.font)
                    mic_str = "MUTED" if muted else "LIVE"
                    draw.text((5, 25), f"Mic: {mic_str}", fill="white", font=self.font)
            except Exception as e:
                print(f"Display error: {e}")

    def clear(self):
        if self.device is None:
            return
        with self.lock:
            try:
                with canvas(self.device) as draw:
                    draw.rectangle(self.device.bounding_box, outline="black", fill="black")
            except Exception as e:
                print(f"Display clear error: {e}")


# ----------------------------------------------------------------------
# ButtonHandler (GPIO 17)
# ----------------------------------------------------------------------
class ButtonHandler:
    def __init__(self, state, ringtone_player, sock, running):
        self.state = state
        self.ringtone_player = ringtone_player
        self.sock = sock
        self.running = running
        self.pin = 17
        self.long_press_time = 2.0
        self.debounce = 0.05
        self.pressed_since = None
        self.last_state = 1

        GPIO.setmode(GPIO.BCM)
        GPIO.setup(self.pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

    def start(self):
        self.thread = threading.Thread(target=self._monitor, daemon=True)
        self.thread.start()

    def _monitor(self):
        while self.running.is_set():
            try:
                current = GPIO.input(self.pin)
                now = time.time()

                if current == 0 and self.last_state == 1:
                    self.pressed_since = now
                elif current == 1 and self.last_state == 0:
                    if self.pressed_since is not None:
                        duration = now - self.pressed_since
                        self._handle_press(duration)
                        self.pressed_since = None

                self.last_state = current
                time.sleep(self.debounce)
            except Exception as e:
                print(f"Button monitor error: {e}")
                time.sleep(0.1)

    def _handle_press(self, duration):
        with self.state.lock:
            current_state = self.state.state

        if duration < self.long_press_time:
            if current_state == "idle":
                self._call()
            elif current_state == "ringing":
                self._answer()
            elif current_state == "calling":
                self._cancel()
            elif current_state == "in_call":
                self._end()
        else:
            if current_state == "ringing":
                self._decline()

    def _call(self):
        with self.state.lock:
            if self.state.state != "idle":
                return
            if send_frame(self.sock, CONTROL_TYPE, b"CALL"):
                self.state.state = "calling"
                print("\n📞 Calling server...")
            else:
                print("\n❌ Failed to send call request")

    def _answer(self):
        with self.state.lock:
            if self.state.state != "ringing":
                return
            
            # Stop ringtone first (this will handle stream transition)
            self.ringtone_player.stop_ringing()
            
            # Small delay to ensure ringtone is fully stopped
            time.sleep(0.3)
            
            if send_frame(self.sock, CONTROL_TYPE, b"ACCEPT"):
                self.state.state = "in_call"
                print("\n✅ Call answered. You are now in a call.")
            else:
                print("\n❌ Failed to send answer")
                self.state.state = "idle"

    def _decline(self):
        with self.state.lock:
            if self.state.state != "ringing":
                return
            self.ringtone_player.stop_ringing()
            time.sleep(0.2)
            if send_frame(self.sock, CONTROL_TYPE, b"DECLINE"):
                self.state.state = "idle"
                print("\n❌ Call declined.")
            else:
                print("\n❌ Failed to send decline")
                self.state.state = "idle"

    def _cancel(self):
        with self.state.lock:
            if self.state.state != "calling":
                return
            self.ringtone_player.stop_ringing()
            time.sleep(0.2)
            if send_frame(self.sock, CONTROL_TYPE, b"END"):
                self.state.state = "idle"
                print("\n❌ Call cancelled.")
            else:
                print("\n❌ Failed to cancel call")

    def _end(self):
        with self.state.lock:
            if self.state.state != "in_call":
                return
            if send_frame(self.sock, CONTROL_TYPE, b"END"):
                self.state.state = "idle"
                print("\n🔚 Call ended.")
            else:
                print("\n❌ Failed to send end call")


# ----------------------------------------------------------------------
# Audio playback thread with better error handling
# ----------------------------------------------------------------------
def audio_playback_thread(audio_manager, audio_queue, running):
    while running.is_set():
        try:
            data = audio_queue.get(timeout=0.1)
            if data:
                audio_manager.write_output(data)
        except queue.Empty:
            pass
        except Exception as e:
            print(f"Playback error: {e}")
            time.sleep(0.1)


# ----------------------------------------------------------------------
# Receiver thread
# ----------------------------------------------------------------------
def receiver_thread(sock, state, audio_queue, ringtone_player, running):
    while running.is_set():
        try:
            frame = recv_frame(sock)
            if frame is None:
                print("\n⚠️  Server disconnected.")
                running.clear()
                break
            typ, data = frame
            if typ == AUDIO_TYPE:
                if state.get() == "in_call":
                    try:
                        audio_queue.put(data, timeout=0.1)
                    except queue.Full:
                        pass
            elif typ == CONTROL_TYPE:
                msg = data.decode()
                handle_control(msg, state, ringtone_player)
        except Exception as e:
            print(f"Receiver error: {e}")
            running.clear()
            break


# ----------------------------------------------------------------------
# Control message handler
# ----------------------------------------------------------------------
def handle_control(msg, state, ringtone_player):
    current = state.get()
    if msg == "CALL":
        if current == "idle":
            print("\n📞 Incoming call from server! Type 'A' to answer, 'D' to decline.")
            ringtone_player.start_ringing()
            state.set("ringing")
    elif msg == "ACCEPT":
        if current == "calling":
            ringtone_player.stop_ringing()
            time.sleep(0.2)
            print("\n✅ Call accepted. You are now in a call.")
            state.set("in_call")
    elif msg == "DECLINE":
        if current == "calling":
            ringtone_player.stop_ringing()
            time.sleep(0.2)
            print("\n❌ Call declined by server.")
            state.set("idle")
    elif msg == "END":
        if current == "in_call":
            print("\n🔚 Call ended by server.")
            state.set("idle")
        elif current == "ringing":
            ringtone_player.stop_ringing()
            time.sleep(0.2)
            print("\n🔚 Incoming call cancelled by server.")
            state.set("idle")
        elif current == "calling":
            ringtone_player.stop_ringing()
            time.sleep(0.2)
            print("\n❌ Call cancelled by server.")
            state.set("idle")
    elif msg == "BUSY":
        if current == "calling":
            ringtone_player.stop_ringing()
            time.sleep(0.2)
            print("\n⏰ Server is busy.")
            state.set("idle")
    elif msg == "CANCEL":
        if current == "calling":
            ringtone_player.stop_ringing()
            time.sleep(0.2)
            print("\n❌ Call cancelled.")
            state.set("idle")
    else:
        print(f"\n⚠️  Unknown control message: {msg}")


# ----------------------------------------------------------------------
# Display update thread
# ----------------------------------------------------------------------
def display_loop(display, state, running):
    while running.is_set():
        try:
            with state.lock:
                current_state = state.state
                muted = state.muted
            display.update(current_state, muted)
            time.sleep(0.5)
        except Exception as e:
            print(f"Display loop error: {e}")
            time.sleep(1)


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def main():
    # Check if running in interactive mode
    interactive = sys.stdin.isatty()
    if not interactive:
        print("📱 Running in non-interactive mode (systemd)")
    
    # Initialize display controller first
    display = DisplayController()

    # Show "Connecting..." on OLED immediately
    if display.device is not None:
        try:
            with canvas(display.device) as draw:
                draw.text((5, 5), "Connecting...", fill="white", font=display.font)
                draw.text((5, 25), f"Server: {SERVER_IP}", fill="white", font=display.font)
        except:
            pass
        print("🔄 Attempting to connect to server...")
    else:
        print("🔄 Attempting to connect to server...")

    # Connect to server with retry logic
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    connected = False
    retry_count = 0
    max_retries = 30

    while not connected and retry_count < max_retries:
        try:
            sock.connect((SERVER_IP, PORT))
            connected = True
            print(f"✅ Connected to server {SERVER_IP}:{PORT}")
            
            if display.device is not None:
                try:
                    with canvas(display.device) as draw:
                        draw.text((5, 5), "Connected!", fill="white", font=display.font)
                        draw.text((5, 25), f"Server: {SERVER_IP}", fill="white", font=display.font)
                except:
                    pass
                time.sleep(1)
            
        except Exception as e:
            retry_count += 1
            if retry_count % 5 == 0:
                print(f"⏳ Waiting for server... (attempt {retry_count}/{max_retries})")
                
                if display.device is not None:
                    try:
                        with canvas(display.device) as draw:
                            draw.text((5, 5), "Connecting...", fill="white", font=display.font)
                            draw.text((5, 25), f"Attempt: {retry_count}/{max_retries}", fill="white", font=display.font)
                    except:
                        pass
            
            time.sleep(1)

    if not connected:
        print(f"❌ Could not connect to server after {max_retries} attempts")
        
        if display.device is not None:
            try:
                with canvas(display.device) as draw:
                    draw.text((5, 5), "Connection", fill="white", font=display.font)
                    draw.text((5, 25), "Failed!", fill="white", font=display.font)
            except:
                pass
            time.sleep(2)
        
        return

    # Setup PyAudio
    p = pyaudio.PyAudio()

    # Initialize audio manager
    audio_manager = AudioManager(p)
    if not audio_manager.input_stream or not audio_manager.output_stream:
        print("❌ Failed to initialize audio streams")
        sock.close()
        p.terminate()
        return

    # Initialize ringtone player
    ringtone_player = RingtonePlayer(p, audio_manager)

    # Shared resources
    state = CallState()
    audio_queue = queue.Queue(maxsize=10)  # Reduced queue size
    running = threading.Event()
    running.set()

    # Start receiver thread
    recv_thread = threading.Thread(target=receiver_thread,
                                    args=(sock, state, audio_queue, ringtone_player, running),
                                    daemon=True)
    recv_thread.start()

    # Start audio playback thread
    play_thread = threading.Thread(target=audio_playback_thread,
                                   args=(audio_manager, audio_queue, running),
                                   daemon=True)
    play_thread.start()

    # Start display update thread
    if display.device is not None:
        disp_thread = threading.Thread(target=display_loop,
                                       args=(display, state, running),
                                       daemon=True)
        disp_thread.start()
    else:
        print("ℹ️  Display thread not started (no display).")

    # Start button handler
    button = ButtonHandler(state, ringtone_player, sock, running)
    button.start()

    # Send thread (audio capture)
    def send_audio():
        while running.is_set():
            try:
                with state.lock:
                    in_call = (state.state == "in_call")
                    muted = state.muted
                if in_call and not muted:
                    data = audio_manager.read_input()
                    if data:
                        if not send_frame(sock, AUDIO_TYPE, data):
                            break
                else:
                    time.sleep(0.01)
            except Exception as e:
                print(f"Send audio error: {e}")
                time.sleep(0.1)

    send_thread = threading.Thread(target=send_audio, daemon=True)
    send_thread.start()

    # Print welcome message
    if interactive:
        print("\n" + "="*50)
        print("           📱 CLIENT READY")
        print("="*50)
        print("Commands:")
        print("  📞  C  - Call server (press again to cancel)")
        print("  ✅  A  - Answer incoming call")
        print("  ❌  D  - Decline incoming call")
        print("  🔚  E  - End current call")
        print("  🔇  M  - Toggle mute")
        print("  ❓  H  - Show this help")
        print("  🚪  Q  - Quit")
        print("-"*50)
        print(f"Status: {state.get().upper()}")
        print(f"Mic: {'🔇 MUTED' if state.muted else '🎤 LIVE'}")
        print("="*50)
    else:
        print("📱 Client running in background. Use GPIO button for control.")
        if display.device is not None:
            try:
                with canvas(display.device) as draw:
                    draw.text((5, 5), "Background Mode", fill="white", font=display.font)
                    draw.text((5, 25), "Use button", fill="white", font=display.font)
            except:
                pass
            time.sleep(2)

    try:
        if interactive:
            while running.is_set():
                try:
                    cmd = input("\nEnter command: ").lower().strip()
                except EOFError:
                    break
                except KeyboardInterrupt:
                    break

                if cmd == 'q':
                    print("👋 Quitting...")
                    break
                elif cmd == 'h':
                    print("\nCommands:")
                    print("  C - Call server (press again to cancel)")
                    print("  A - Answer incoming call")
                    print("  D - Decline incoming call")
                    print("  E - End current call")
                    print("  M - Toggle mute")
                    print("  H - Show this help")
                    print("  Q - Quit")
                elif cmd == 'm':
                    with state.lock:
                        state.muted = not state.muted
                    print(f"Mic {'🔇 MUTED' if state.muted else '🎤 LIVE'}")
                elif cmd == 'c':
                    with state.lock:
                        if state.state == "idle":
                            if send_frame(sock, CONTROL_TYPE, b"CALL"):
                                state.state = "calling"
                                print("📞 Calling server...")
                            else:
                                print("❌ Failed to send call request")
                        elif state.state == "calling":
                            if send_frame(sock, CONTROL_TYPE, b"END"):
                                state.state = "idle"
                                ringtone_player.stop_ringing()
                                print("❌ Call cancelled.")
                            else:
                                print("❌ Failed to cancel call")
                        else:
                            print(f"⚠️  Cannot call now (state: {state.state})")
                elif cmd == 'a':
                    with state.lock:
                        if state.state == "ringing":
                            ringtone_player.stop_ringing()
                            time.sleep(0.3)
                            if send_frame(sock, CONTROL_TYPE, b"ACCEPT"):
                                state.state = "in_call"
                                print("✅ Call answered. You are now in a call.")
                            else:
                                print("❌ Failed to send answer")
                                state.state = "idle"
                        else:
                            print("⚠️  No incoming call to answer.")
                elif cmd == 'd':
                    with state.lock:
                        if state.state == "ringing":
                            ringtone_player.stop_ringing()
                            time.sleep(0.2)
                            if send_frame(sock, CONTROL_TYPE, b"DECLINE"):
                                state.state = "idle"
                                print("❌ Call declined.")
                            else:
                                print("❌ Failed to send decline")
                                state.state = "idle"
                        else:
                            print("⚠️  No incoming call to decline.")
                elif cmd == 'e':
                    with state.lock:
                        if state.state == "in_call":
                            if send_frame(sock, CONTROL_TYPE, b"END"):
                                state.state = "idle"
                                print("🔚 Call ended.")
                            else:
                                print("❌ Failed to send end call")
                        elif state.state == "ringing":
                            ringtone_player.stop_ringing()
                            time.sleep(0.2)
                            if send_frame(sock, CONTROL_TYPE, b"DECLINE"):
                                state.state = "idle"
                                print("🔚 Incoming call cancelled.")
                            else:
                                state.state = "idle"
                        else:
                            print("⚠️  Not in a call.")
                else:
                    print("❓ Unknown command. Type 'H' for help.")
        else:
            print("📱 Non-interactive mode active. Press Ctrl+C to stop.")
            while running.is_set():
                time.sleep(1)

    except KeyboardInterrupt:
        print("\n\n👋 Shutting down...")
    finally:
        print("Cleaning up...")
        running.clear()
        
        # Stop ringtone first
        try:
            ringtone_player.stop_ringing()
        except:
            pass
        
        time.sleep(0.5)
        
        # Close socket
        try:
            sock.close()
        except:
            pass
        
        # Close audio
        try:
            audio_manager.close()
        except:
            pass
        
        # Clear display
        if display.device is not None:
            try:
                display.clear()
            except:
                pass
        
        # Cleanup GPIO
        try:
            GPIO.cleanup()
        except:
            pass
        
        # Terminate PyAudio
        try:
            p.terminate()
        except:
            pass
        
        print("✅ Disconnected successfully.")

if __name__ == "__main__":
    main()
