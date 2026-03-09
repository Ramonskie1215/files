import socket
import pyaudio
import threading
import struct
import time
import queue
import wave
import os
import sys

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
# RingtonePlayer (unchanged from original)
# ----------------------------------------------------------------------
class RingtonePlayer:
    def __init__(self, pyaudio_instance, audio_manager):
        self.ringtone_file = "ringing.wav"
        self.playing = False
        self.thread = None
        self.p = pyaudio_instance
        self.stream = None
        self.audio_manager = audio_manager
        self.lock = threading.Lock()

    def start_ringing(self):
        with self.lock:
            if self.playing:
                return
            self.audio_manager.close_output_stream()
            time.sleep(0.1)
            self.playing = True
            self.thread = threading.Thread(target=self._play_loop, daemon=True)
            self.thread.start()
            print("🔔 Ringtone started...")

    def stop_ringing(self):
        with self.lock:
            self.playing = False
            if self.stream:
                try:
                    if self.stream.is_active():
                        self.stream.stop_stream()
                    self.stream.close()
                except Exception as e:
                    print(f"Error closing ringtone stream: {e}")
                finally:
                    self.stream = None
            if self.thread and self.thread.is_alive():
                self.thread.join(timeout=1.0)
                self.thread = None
            time.sleep(0.1)
            self.audio_manager.reopen_output_stream()
            print("🔔 Ringtone stopped.")

    def _play_loop(self):
        try:
            if not os.path.exists(self.ringtone_file):
                print(f"⚠️  Ringtone file '{self.ringtone_file}' not found. Using beep sound instead.")
                self._play_beep_loop()
                return

            while self.playing:
                try:
                    wf = wave.open(self.ringtone_file, 'rb')
                    sample_width = wf.getsampwidth()
                    channels = wf.getnchannels()
                    framerate = wf.getframerate()

                    if sample_width == 1:
                        audio_format = pyaudio.paInt8
                    elif sample_width == 2:
                        audio_format = pyaudio.paInt16
                    elif sample_width == 3:
                        audio_format = pyaudio.paInt24
                    elif sample_width == 4:
                        audio_format = pyaudio.paFloat32
                    else:
                        audio_format = pyaudio.paInt16

                    try:
                        self.stream = self.p.open(
                            format=audio_format,
                            channels=channels,
                            rate=framerate,
                            output=True,
                            frames_per_buffer=CHUNK
                        )
                    except Exception as e:
                        print(f"Failed to open ringtone stream: {e}")
                        time.sleep(0.5)
                        continue

                    data = wf.readframes(CHUNK)
                    while data and self.playing:
                        try:
                            self.stream.write(data)
                        except Exception as e:
                            print(f"Error writing to ringtone stream: {e}")
                            break
                        data = wf.readframes(CHUNK)

                    if self.stream:
                        try:
                            if self.stream.is_active():
                                self.stream.stop_stream()
                            self.stream.close()
                        except:
                            pass
                        self.stream = None
                    wf.close()

                    if self.playing:
                        time.sleep(0.5)

                except wave.Error as e:
                    print(f"Error reading WAV file: {e}")
                    time.sleep(1)
                except Exception as e:
                    print(f"Ringtone playback error: {e}")
                    time.sleep(1)

        except Exception as e:
            print(f"Fatal ringtone error: {e}")
        finally:
            with self.lock:
                self.playing = False
                time.sleep(0.1)
                self.audio_manager.reopen_output_stream()

    def _play_beep_loop(self):
        while self.playing:
            try:
                sys.stdout.write('\a')
                sys.stdout.flush()
                time.sleep(1)
            except:
                pass
        self.audio_manager.reopen_output_stream()


# ----------------------------------------------------------------------
# Network helpers (unchanged)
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
# Call state (extended with mute)
# ----------------------------------------------------------------------
class CallState:
    def __init__(self):
        self.state = "idle"          # idle, calling, ringing, in_call
        self.muted = False           # microphone muted?
        self.lock = threading.Lock()

    def set(self, new_state):
        with self.lock:
            self.state = new_state

    def get(self):
        with self.lock:
            return self.state


# ----------------------------------------------------------------------
# AudioManager (unchanged)
# ----------------------------------------------------------------------
class AudioManager:
    def __init__(self, pyaudio_instance):
        self.p = pyaudio_instance
        self.input_stream = None
        self.output_stream = None
        self.lock = threading.Lock()
        self.init_streams()

    def init_streams(self):
        try:
            self.close()
            time.sleep(0.1)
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
                frames_per_buffer=CHUNK,
                stream_callback=None
            )
            return True
        except Exception as e:
            print(f"Audio stream init failed: {e}")
            return False

    def close_output_stream(self):
        with self.lock:
            if self.output_stream:
                try:
                    if self.output_stream.is_active():
                        self.output_stream.stop_stream()
                    self.output_stream.close()
                except Exception as e:
                    print(f"Error closing output stream: {e}")
                finally:
                    self.output_stream = None

    def reopen_output_stream(self):
        with self.lock:
            if self.output_stream is None:
                try:
                    time.sleep(0.1)
                    self.output_stream = self.p.open(
                        format=FORMAT,
                        channels=CHANNELS,
                        rate=RATE,
                        input=False,
                        output=True,
                        frames_per_buffer=CHUNK,
                        stream_callback=None
                    )
                except Exception as e:
                    print(f"Failed to reopen output stream: {e}")

    def write_output(self, data):
        with self.lock:
            if self.output_stream:
                try:
                    self.output_stream.write(data)
                except Exception as e:
                    print(f"Error writing to output stream: {e}")

    def read_input(self):
        if self.input_stream:
            try:
                return self.input_stream.read(CHUNK, exception_on_overflow=False)
            except Exception as e:
                print(f"Error reading from input stream: {e}")
                return None
        return None

    def close(self):
        with self.lock:
            if self.input_stream:
                try:
                    if self.input_stream.is_active():
                        self.input_stream.stop_stream()
                    self.input_stream.close()
                except:
                    pass
                self.input_stream = None
            if self.output_stream:
                try:
                    if self.output_stream.is_active():
                        self.output_stream.stop_stream()
                    self.output_stream.close()
                except:
                    pass
                self.output_stream = None


# ----------------------------------------------------------------------
# DisplayController (OLED)
# ----------------------------------------------------------------------
class DisplayController:
    def __init__(self):
        self.device = None
        self.lock = threading.Lock()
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
# ButtonHandler (GPIO 17) – updated to call when idle
# ----------------------------------------------------------------------
class ButtonHandler:
    def __init__(self, state, ringtone_player, sock, running):
        self.state = state
        self.ringtone_player = ringtone_player
        self.sock = sock
        self.running = running
        self.pin = 17
        self.long_press_time = 2.0          # seconds
        self.debounce = 0.05                 # polling interval
        self.pressed_since = None
        self.last_state = 1                   # unpressed = HIGH

        GPIO.setmode(GPIO.BCM)
        GPIO.setup(self.pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

    def start(self):
        self.thread = threading.Thread(target=self._monitor, daemon=True)
        self.thread.start()

    def _monitor(self):
        while self.running.is_set():
            current = GPIO.input(self.pin)   # 0 = pressed, 1 = released
            now = time.time()

            if current == 0 and self.last_state == 1:   # falling edge
                self.pressed_since = now
            elif current == 1 and self.last_state == 0: # rising edge
                if self.pressed_since is not None:
                    duration = now - self.pressed_since
                    self._handle_press(duration)
                    self.pressed_since = None

            self.last_state = current
            time.sleep(self.debounce)

    def _handle_press(self, duration):
        with self.state.lock:
            current_state = self.state.state

        if duration < self.long_press_time:          # short press
            if current_state == "idle":
                self._call()
            elif current_state == "ringing":
                self._answer()
            elif current_state == "calling":
                self._cancel()
            elif current_state == "in_call":
                self._end()
        else:                                         # long press
            if current_state == "ringing":
                self._decline()
            # long press ignored in other states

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
            self.ringtone_player.stop_ringing()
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
# Audio playback thread (unchanged)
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
            break


# ----------------------------------------------------------------------
# Receiver thread (unchanged)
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
                    audio_queue.put(data)
            elif typ == CONTROL_TYPE:
                msg = data.decode()
                handle_control(msg, state, ringtone_player)
        except Exception as e:
            print(f"Receiver error: {e}")
            running.clear()
            break


# ----------------------------------------------------------------------
# Control message handler (unchanged)
# ----------------------------------------------------------------------
def handle_control(msg, state, ringtone_player):
    current = state.get()
    if msg == "CALL":
        if current == "idle":
            print("\n📞 Incoming call from server! Type 'A' to answer, 'D' to decline.")
            ringtone_player.start_ringing()
            state.set("ringing")
        elif current == "in_call":
            pass
        else:
            pass
    elif msg == "ACCEPT":
        if current == "calling":
            ringtone_player.stop_ringing()
            print("\n✅ Call accepted. You are now in a call.")
            state.set("in_call")
        else:
            print("\n⚠️  Unexpected ACCEPT.")
    elif msg == "DECLINE":
        if current == "calling":
            ringtone_player.stop_ringing()
            print("\n❌ Call declined by server.")
            state.set("idle")
        else:
            print("\n⚠️  Unexpected DECLINE.")
    elif msg == "END":
        if current == "in_call":
            print("\n🔚 Call ended by server.")
            state.set("idle")
        elif current == "ringing":
            ringtone_player.stop_ringing()
            print("\n🔚 Incoming call cancelled by server.")
            state.set("idle")
        elif current == "calling":
            ringtone_player.stop_ringing()
            print("\n❌ Call cancelled by server.")
            state.set("idle")
        else:
            print("\n⚠️  Unexpected END.")
    elif msg == "BUSY":
        if current == "calling":
            ringtone_player.stop_ringing()
            print("\n⏰ Server is busy.")
            state.set("idle")
        else:
            print("\n⚠️  Unexpected BUSY.")
    elif msg == "CANCEL":
        if current == "calling":
            ringtone_player.stop_ringing()
            print("\n❌ Call cancelled.")
            state.set("idle")
        else:
            print("\n⚠️  Unexpected CANCEL.")
    else:
        print(f"\n⚠️  Unknown control message: {msg}")


# ----------------------------------------------------------------------
# Display update thread
# ----------------------------------------------------------------------
def display_loop(display, state, running):
    while running.is_set():
        with state.lock:
            current_state = state.state
            muted = state.muted
        display.update(current_state, muted)
        time.sleep(0.5)


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def main():
    # Connect to server
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    try:
        sock.connect((SERVER_IP, PORT))
        print(f"✅ Connected to server {SERVER_IP}:{PORT}")
    except Exception as e:
        print(f"❌ Connection failed: {e}")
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

    # Initialize display controller
    display = DisplayController()

    # Shared resources
    state = CallState()
    audio_queue = queue.Queue(maxsize=20)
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

    # Start display update thread (only if display is available)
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

    # Send thread (audio capture) - uses state.muted with lock
    def send_audio():
        while running.is_set():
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

    send_thread = threading.Thread(target=send_audio, daemon=True)
    send_thread.start()

    # Print welcome message and commands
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

    try:
        while running.is_set():
            try:
                cmd = input("\nEnter command: ").lower().strip()
            except EOFError:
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
                        if send_frame(sock, CONTROL_TYPE, b"DECLINE"):
                            state.state = "idle"
                            print("🔚 Incoming call cancelled.")
                        else:
                            state.state = "idle"
                    else:
                        print("⚠️  Not in a call.")
            else:
                print("❓ Unknown command. Type 'H' for help.")

    except KeyboardInterrupt:
        print("\n\n👋 Shutting down...")
    finally:
        running.clear()
        ringtone_player.stop_ringing()
        time.sleep(0.5)
        sock.close()
        audio_manager.close()
        if display.device is not None:
            display.clear()
        GPIO.cleanup()
        p.terminate()
        print("✅ Disconnected successfully.")

if __name__ == "__main__":
    main()