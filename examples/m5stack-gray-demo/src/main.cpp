#include <Arduino.h>
#include <M5Unified.h>

namespace {

constexpr uint32_t kTelemetryIntervalMs = 2000;
constexpr uint32_t kUiRefreshIntervalMs = 150;

uint32_t g_last_telemetry_ms = 0;
uint32_t g_last_ui_ms = 0;
uint32_t g_boot_count = 0;
String g_serial_buf;
String g_last_cmd = "none";

void drawScreen(bool has_imu, float ax, float ay, float az) {
  auto& disp = M5.Display;
  disp.startWrite();
  disp.fillRect(0, 36, disp.width(), disp.height() - 36, TFT_BLACK);

  disp.setTextSize(2);
  disp.setTextColor(TFT_CYAN, TFT_BLACK);
  disp.setCursor(10, 44);
  disp.printf("Uptime: %lu s", static_cast<unsigned long>(millis() / 1000));

  disp.setCursor(10, 72);
  disp.setTextColor(TFT_GREEN, TFT_BLACK);
  disp.printf("Heap:   %lu KB", static_cast<unsigned long>(ESP.getFreeHeap() / 1024));

  disp.setCursor(10, 108);
  disp.setTextColor(TFT_YELLOW, TFT_BLACK);
  if (has_imu) {
    disp.printf("IMU X:  %+.2f g", ax);
    disp.setCursor(10, 134);
    disp.printf("IMU Y:  %+.2f g", ay);
    disp.setCursor(10, 160);
    disp.printf("IMU Z:  %+.2f g", az);
  } else {
    disp.print("IMU:    not detected");
  }

  disp.setCursor(10, 194);
  disp.setTextColor(TFT_WHITE, TFT_BLACK);
  disp.printf("Last cmd: %s", g_last_cmd.c_str());

  disp.setTextSize(1);
  disp.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
  disp.setCursor(10, 222);
  disp.print("[BtnA] Beep   [BtnB] Info   [BtnC] Ping");
  disp.endWrite();
}

void printDeviceInfo() {
  uint64_t mac = ESP.getEfuseMac();
  Serial.printf(
      "[info] model=%s rev=%d cpu=%uMHz heap=%lu flash=%luMB mac=%04X%08X\n",
      ESP.getChipModel(),
      ESP.getChipRevision(),
      ESP.getCpuFreqMHz(),
      static_cast<unsigned long>(ESP.getFreeHeap()),
      static_cast<unsigned long>(ESP.getFlashChipSize() / (1024 * 1024)),
      static_cast<uint16_t>(mac >> 32),
      static_cast<uint32_t>(mac));
}

void handleSerialCommand(const String& raw) {
  String cmd = raw;
  cmd.trim();
  if (cmd.isEmpty()) {
    return;
  }
  g_last_cmd = cmd;
  if (cmd.equalsIgnoreCase("ping")) {
    Serial.println("pong");
  } else if (cmd.equalsIgnoreCase("info")) {
    printDeviceInfo();
  } else if (cmd.equalsIgnoreCase("imu")) {
    float ax = 0.0f, ay = 0.0f, az = 0.0f;
    if (M5.Imu.isEnabled() && M5.Imu.getAccel(&ax, &ay, &az)) {
      Serial.printf("[imu] ax=%.3f ay=%.3f az=%.3f\n", ax, ay, az);
    } else {
      Serial.println("[imu] disabled");
    }
  } else if (cmd.equalsIgnoreCase("help")) {
    Serial.println("[help] commands: ping, info, imu, help");
  } else {
    Serial.printf("[echo] %s\n", cmd.c_str());
  }
}

void pollSerial() {
  while (Serial.available() > 0) {
    char ch = static_cast<char>(Serial.read());
    if (ch == '\r' || ch == '\n') {
      if (!g_serial_buf.isEmpty()) {
        handleSerialCommand(g_serial_buf);
        g_serial_buf = "";
      }
    } else if (g_serial_buf.length() < 128) {
      g_serial_buf += ch;
    }
  }
}

}  // namespace

void setup() {
  auto cfg = M5.config();
  M5.begin(cfg);
  Serial.begin(115200);
  delay(150);

  M5.Display.setRotation(1);
  M5.Display.fillScreen(TFT_BLACK);
  M5.Display.fillRect(0, 0, M5.Display.width(), 32, TFT_NAVY);
  M5.Display.setTextSize(2);
  M5.Display.setTextColor(TFT_WHITE, TFT_NAVY);
  M5.Display.setCursor(10, 8);
  M5.Display.print("M5Stack Gray + micro-bridge");

  Serial.println();
  Serial.println("=== M5Stack Gray Demo (flashed via micro-bridge) ===");
  printDeviceInfo();
  Serial.printf("[boot] imu_enabled=%s (send 'help' for serial commands)\n",
                M5.Imu.isEnabled() ? "true" : "false");
}

void loop() {
  M5.update();
  pollSerial();

  if (M5.BtnA.wasPressed()) {
    g_last_cmd = "BtnA";
    M5.Speaker.tone(1000, 80);
    Serial.println("[btn] A pressed");
  }
  if (M5.BtnB.wasPressed()) {
    g_last_cmd = "BtnB";
    printDeviceInfo();
  }
  if (M5.BtnC.wasPressed()) {
    g_last_cmd = "BtnC";
    Serial.println("[btn] C pressed -> pong");
  }

  float ax = 0.0f, ay = 0.0f, az = 0.0f;
  bool has_imu = M5.Imu.isEnabled() && M5.Imu.getAccel(&ax, &ay, &az);

  uint32_t now = millis();
  if (now - g_last_ui_ms >= kUiRefreshIntervalMs) {
    g_last_ui_ms = now;
    drawScreen(has_imu, ax, ay, az);
  }

  if (now - g_last_telemetry_ms >= kTelemetryIntervalMs) {
    g_last_telemetry_ms = now;
    ++g_boot_count;
    Serial.printf("[telemetry #%lu] uptime=%lus heap=%lu imu=(%.2f,%.2f,%.2f)\n",
                  static_cast<unsigned long>(g_boot_count),
                  static_cast<unsigned long>(now / 1000),
                  static_cast<unsigned long>(ESP.getFreeHeap()),
                  ax,
                  ay,
                  az);
  }

  delay(10);
}
