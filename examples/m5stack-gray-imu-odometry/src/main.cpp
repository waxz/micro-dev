#include <Arduino.h>
#include <M5Unified.h>
#include <algorithm>
#include <cmath>

#include "imu_odometry.hpp"

namespace {

constexpr int kPanelW = 156;
constexpr int kPanelH = 188;
constexpr uint32_t kImuPeriodUs = 5000;      // 200 Hz IMU update
constexpr uint32_t kUiPeriodMs = 40;         // 25 FPS display refresh
constexpr uint32_t kSerialPeriodMs = 200;    // 5 Hz serial telemetry
constexpr uint32_t kTrailPeriodMs = 60;
constexpr size_t kMaxTrailPoints = 240;

enum class TrajView : uint8_t {
  kTopXY = 0,
  kIso3D = 1,
  kSideXZ = 2,
};

M5Canvas g_pose_canvas(&M5.Display);
M5Canvas g_traj_canvas(&M5.Display);

odom::ImuOdometry6DoF g_odom;
odom::Vec3 g_trail[kMaxTrailPoints];
size_t g_trail_head = 0;
size_t g_trail_count = 0;
TrajView g_view = TrajView::kTopXY;

uint32_t g_last_imu_us = 0;
uint32_t g_last_ui_ms = 0;
uint32_t g_last_serial_ms = 0;
uint32_t g_last_trail_ms = 0;
uint32_t g_hz_count = 0;
uint32_t g_hz_window_ms = 0;
uint16_t g_imu_hz = 0;
String g_serial_buf;

void clearTrail() {
  g_trail_head = 0;
  g_trail_count = 1;
  g_trail[0] = g_odom.position();
}

void pushTrailPoint(const odom::Vec3& p) {
  if (g_trail_count > 0) {
    size_t last = (g_trail_head + g_trail_count - 1) % kMaxTrailPoints;
    odom::Vec3 d = {p.x - g_trail[last].x, p.y - g_trail[last].y, p.z - g_trail[last].z};
    if (odom::norm3(d) < 0.003f) {
      return;
    }
  }
  if (g_trail_count < kMaxTrailPoints) {
    size_t idx = (g_trail_head + g_trail_count) % kMaxTrailPoints;
    g_trail[idx] = p;
    ++g_trail_count;
  } else {
    g_trail[g_trail_head] = p;
    g_trail_head = (g_trail_head + 1) % kMaxTrailPoints;
  }
}

void calibrateStationary(uint16_t samples = 150) {
  M5.Display.fillRect(0, 24, 320, 190, TFT_BLACK);
  M5.Display.setTextSize(2);
  M5.Display.setTextColor(TFT_YELLOW, TFT_BLACK);
  M5.Display.setCursor(26, 98);
  M5.Display.print("Calibrating IMU...");
  M5.Display.setTextSize(1);
  M5.Display.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
  M5.Display.setCursor(58, 126);
  M5.Display.print("Keep M5Stack still for ~1s");

  odom::Vec3 acc_sum{};
  odom::Vec3 gyro_sum{};
  uint16_t collected = 0;
  for (uint16_t i = 0; i < samples; ++i) {
    M5.Imu.update();
    m5::IMU_Class::imu_data_t d;
    M5.Imu.getImuData(&d);
    acc_sum.x += d.accel.x;
    acc_sum.y += d.accel.y;
    acc_sum.z += d.accel.z;
    gyro_sum.x += d.gyro.x;
    gyro_sum.y += d.gyro.y;
    gyro_sum.z += d.gyro.z;
    ++collected;
    delay(6);
  }

  float inv = 1.0f / static_cast<float>(std::max<uint16_t>(1, collected));
  odom::Vec3 gyro_bias = {gyro_sum.x * inv, gyro_sum.y * inv, gyro_sum.z * inv};
  odom::Vec3 rest_acc = {acc_sum.x * inv, acc_sum.y * inv, acc_sum.z * inv};
  g_odom.setCalibration(gyro_bias, rest_acc);
  clearTrail();

  Serial.printf("[cal] gyro_bias=(%.3f,%.3f,%.3f)dps rest_acc=(%.3f,%.3f,%.3f)g\n",
                gyro_bias.x, gyro_bias.y, gyro_bias.z,
                rest_acc.x, rest_acc.y, rest_acc.z);
}

struct Pt2 {
  int16_t x;
  int16_t y;
};

Pt2 projectPoseVertex(const odom::Quat& q, const odom::Vec3& body_pt) {
  odom::Vec3 w = odom::rotateBodyToWorld(q, body_pt);
  // Camera looking from front-above isometric angle: screen +X=world +Y, screen -Y=world +Z with mild perspective
  constexpr float kCamTiltCos = 0.866f;
  constexpr float kCamTiltSin = 0.500f;
  float rx = w.y;
  float ry = w.z * kCamTiltCos - w.x * kCamTiltSin;
  float depth = w.x * kCamTiltCos + w.z * kCamTiltSin;
  float scale = 48.0f / (3.2f - depth * 0.45f);
  return {
      static_cast<int16_t>(kPanelW / 2 + rx * scale),
      static_cast<int16_t>(kPanelH / 2 - ry * scale),
  };
}

void drawPosePanel() {
  auto& s = g_pose_canvas;
  s.fillSprite(TFT_BLACK);
  s.drawRect(0, 0, kPanelW, kPanelH, TFT_DARKGREY);

  const odom::Quat q = g_odom.orientation();
  const odom::EulerDeg e = g_odom.eulerDeg();

  // 8 corners of an M5Stack-proportioned prism
  constexpr float hx = 0.85f, hy = 0.85f, hz = 0.30f;
  const odom::Vec3 corners[8] = {
      {-hx, -hy, -hz}, {+hx, -hy, -hz}, {+hx, +hy, -hz}, {-hx, +hy, -hz},
      {-hx, -hy, +hz}, {+hx, -hy, +hz}, {+hx, +hy, +hz}, {-hx, +hy, +hz},
  };
  Pt2 p[8];
  for (int i = 0; i < 8; ++i) {
    p[i] = projectPoseVertex(q, corners[i]);
  }

  // Bottom face (dim), vertical pillars, top face (bright cyan)
  for (int i = 0; i < 4; ++i) {
    int n = (i + 1) & 3;
    s.drawLine(p[i].x, p[i].y, p[n].x, p[n].y, TFT_DARKGREEN);
    s.drawLine(p[i].x, p[i].y, p[i + 4].x, p[i + 4].y, TFT_LIGHTGREY);
    s.drawLine(p[i + 4].x, p[i + 4].y, p[n + 4].x, p[n + 4].y, TFT_CYAN);
  }
  // Diagonal on top face to highlight orientation
  s.drawLine(p[4].x, p[4].y, p[6].x, p[6].y, TFT_NAVY);

  // RGB body triad
  Pt2 origin = projectPoseVertex(q, {0, 0, 0});
  Pt2 ax = projectPoseVertex(q, {1.25f, 0, 0});
  Pt2 ay = projectPoseVertex(q, {0, 1.25f, 0});
  Pt2 az = projectPoseVertex(q, {0, 0, 1.00f});
  s.drawLine(origin.x, origin.y, ax.x, ax.y, TFT_RED);
  s.drawLine(origin.x, origin.y, ay.x, ay.y, TFT_GREEN);
  s.drawLine(origin.x, origin.y, az.x, az.y, TFT_BLUE);
  s.fillCircle(ax.x, ax.y, 2, TFT_RED);
  s.fillCircle(ay.x, ay.y, 2, TFT_GREEN);
  s.fillCircle(az.x, az.y, 2, TFT_BLUE);

  s.setTextSize(1);
  s.setTextColor(TFT_WHITE, TFT_BLACK);
  s.setCursor(6, 5);
  s.print("POSE 3D (R/G/B=X/Y/Z)");

  s.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
  s.setCursor(6, kPanelH - 22);
  s.printf("R:%+5.1f P:%+5.1f", e.roll, e.pitch);
  s.setCursor(6, kPanelH - 12);
  s.printf("Y:%+5.1f deg", e.yaw);

  s.pushSprite(2, 24);
}

void projectTrajPoint(const odom::Vec3& p, TrajView view, float& u, float& v) {
  if (view == TrajView::kTopXY) {
    u = p.x;
    v = p.y;
  } else if (view == TrajView::kSideXZ) {
    u = p.x;
    v = p.z;
  } else {
    // Isometric 3D projection
    u = (p.x - p.y) * 0.7071f;
    v = p.z - (p.x + p.y) * 0.408f;
  }
}

void drawTrajectoryPanel() {
  auto& s = g_traj_canvas;
  s.fillSprite(TFT_BLACK);
  s.drawRect(0, 0, kPanelW, kPanelH, TFT_DARKGREY);

  // Compute bounding box around trajectory for auto-scaling (min half-span 0.25 m)
  float min_u = -0.25f, max_u = 0.25f;
  float min_v = -0.25f, max_v = 0.25f;
  for (size_t i = 0; i < g_trail_count; ++i) {
    const odom::Vec3& pt = g_trail[(g_trail_head + i) % kMaxTrailPoints];
    float u = 0.0f, v = 0.0f;
    projectTrajPoint(pt, g_view, u, v);
    min_u = std::min(min_u, u);
    max_u = std::max(max_u, u);
    min_v = std::min(min_v, v);
    max_v = std::max(max_v, v);
  }
  float span = std::max(max_u - min_u, max_v - min_v) * 1.25f;
  span = std::max(span, 0.50f);
  float center_u = 0.5f * (min_u + max_u);
  float center_v = 0.5f * (min_v + max_v);
  float px_per_m = static_cast<float>(std::min(kPanelW - 20, kPanelH - 36)) / span;

  auto toScreen = [&](float u, float v) -> Pt2 {
    return {
        static_cast<int16_t>(kPanelW / 2 + (u - center_u) * px_per_m),
        static_cast<int16_t>((kPanelH + 8) / 2 - (v - center_v) * px_per_m),
    };
  };

  // Origin crosshair
  Pt2 org = toScreen(0.0f, 0.0f);
  s.drawLine(org.x - 6, org.y, org.x + 6, org.y, TFT_DARKGREY);
  s.drawLine(org.x, org.y - 6, org.x, org.y + 6, TFT_DARKGREY);

  // Trail polyline with color ramp
  for (size_t i = 1; i < g_trail_count; ++i) {
    const odom::Vec3& p0 = g_trail[(g_trail_head + i - 1) % kMaxTrailPoints];
    const odom::Vec3& p1 = g_trail[(g_trail_head + i) % kMaxTrailPoints];
    float u0 = 0.0f, v0 = 0.0f, u1 = 0.0f, v1 = 0.0f;
    projectTrajPoint(p0, g_view, u0, v0);
    projectTrajPoint(p1, g_view, u1, v1);
    Pt2 a = toScreen(u0, v0);
    Pt2 b = toScreen(u1, v1);
    uint16_t col = (i + 20 >= g_trail_count) ? TFT_CYAN : TFT_BLUE;
    s.drawLine(a.x, a.y, b.x, b.y, col);
  }

  // Start marker
  if (g_trail_count > 0) {
    float su = 0.0f, sv = 0.0f;
    projectTrajPoint(g_trail[g_trail_head], g_view, su, sv);
    Pt2 sp = toScreen(su, sv);
    s.fillCircle(sp.x, sp.y, 2, TFT_YELLOW);
  }

  // Current pose marker + heading arrow
  const odom::Vec3 pos = g_odom.position();
  float cu = 0.0f, cv = 0.0f;
  projectTrajPoint(pos, g_view, cu, cv);
  Pt2 cp = toScreen(cu, cv);
  odom::Vec3 fwd = odom::rotateBodyToWorld(g_odom.orientation(), {0.15f * span, 0.0f, 0.0f});
  float hu = 0.0f, hv = 0.0f;
  projectTrajPoint({pos.x + fwd.x, pos.y + fwd.y, pos.z + fwd.z}, g_view, hu, hv);
  Pt2 hp = toScreen(hu, hv);
  s.drawLine(cp.x, cp.y, hp.x, hp.y, TFT_RED);
  s.fillCircle(cp.x, cp.y, 3, TFT_GREEN);

  const char* view_name = (g_view == TrajView::kTopXY)    ? "TRAJ TOP X-Y"
                          : (g_view == TrajView::kIso3D) ? "TRAJ ISO 3D"
                                                         : "TRAJ SIDE X-Z";
  s.setTextSize(1);
  s.setTextColor(TFT_WHITE, TFT_BLACK);
  s.setCursor(6, 5);
  s.print(view_name);
  s.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
  s.setCursor(6, kPanelH - 12);
  s.printf("span:%.2fm pts:%u", span, static_cast<unsigned>(g_trail_count));

  s.pushSprite(162, 24);
}

void drawBars() {
  const odom::Vec3 p = g_odom.position();
  const bool zupt = g_odom.zuptActive();

  M5.Display.startWrite();
  M5.Display.fillRect(0, 0, 320, 22, TFT_NAVY);
  M5.Display.setTextSize(1);
  M5.Display.setTextColor(TFT_WHITE, TFT_NAVY);
  M5.Display.setCursor(6, 7);
  M5.Display.print("6-DoF IMU Odometry");

  M5.Display.fillRoundRect(198, 3, 52, 16, 3, zupt ? TFT_DARKGREEN : TFT_ORANGE);
  M5.Display.setTextColor(TFT_WHITE, zupt ? TFT_DARKGREEN : TFT_ORANGE);
  M5.Display.setCursor(209, 7);
  M5.Display.print(zupt ? "ZUPT" : "MOVE");

  M5.Display.setTextColor(TFT_CYAN, TFT_NAVY);
  M5.Display.setCursor(260, 7);
  M5.Display.printf("%3uHz", static_cast<unsigned>(g_imu_hz));

  M5.Display.fillRect(0, 214, 320, 26, TFT_BLACK);
  M5.Display.setTextColor(TFT_YELLOW, TFT_BLACK);
  M5.Display.setCursor(6, 216);
  M5.Display.printf("P:(%+.2f,%+.2f,%+.2f)m", p.x, p.y, p.z);
  M5.Display.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
  M5.Display.setCursor(6, 228);
  M5.Display.print("[A]Cal+Zero   [B]View   [C]ClearPath");
  M5.Display.endWrite();
}

void handleSerialCommand(const String& raw) {
  String cmd = raw;
  cmd.trim();
  if (cmd.isEmpty()) {
    return;
  }
  if (cmd.equalsIgnoreCase("cal")) {
    calibrateStationary();
    drawBars();
  } else if (cmd.equalsIgnoreCase("zero") || cmd.equalsIgnoreCase("clear")) {
    g_odom.resetPose();
    clearTrail();
    Serial.println("[odom] pose & trajectory reset");
  } else if (cmd.equalsIgnoreCase("view")) {
    g_view = static_cast<TrajView>((static_cast<uint8_t>(g_view) + 1) % 3);
    Serial.printf("[odom] view=%u\n", static_cast<unsigned>(g_view));
  } else if (cmd.equalsIgnoreCase("help")) {
    Serial.println("[help] commands: cal, zero, clear, view, help");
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

  g_pose_canvas.setColorDepth(8);
  g_pose_canvas.createSprite(kPanelW, kPanelH);
  g_traj_canvas.setColorDepth(8);
  g_traj_canvas.createSprite(kPanelW, kPanelH);

  Serial.println();
  Serial.println("=== M5Stack Gray 6-DoF IMU Odometry & Visualizer ===");
  Serial.printf("[boot] imu_enabled=%s imu_type=%d\n",
                M5.Imu.isEnabled() ? "true" : "false",
                static_cast<int>(M5.Imu.getType()));

  if (M5.Imu.isEnabled()) {
    calibrateStationary();
  }
  drawBars();
  g_last_imu_us = micros();
  g_hz_window_ms = millis();
}

void loop() {
  M5.update();
  pollSerial();

  if (M5.BtnA.wasPressed()) {
    calibrateStationary();
  }
  if (M5.BtnB.wasPressed()) {
    g_view = static_cast<TrajView>((static_cast<uint8_t>(g_view) + 1) % 3);
  }
  if (M5.BtnC.wasPressed()) {
    g_odom.resetPose();
    clearTrail();
  }

  uint32_t now_us = micros();
  if (now_us - g_last_imu_us >= kImuPeriodUs) {
    float dt_sec = static_cast<float>(now_us - g_last_imu_us) * 1e-6f;
    g_last_imu_us = now_us;

    if (M5.Imu.isEnabled()) {
      M5.Imu.update();
      m5::IMU_Class::imu_data_t d;
      M5.Imu.getImuData(&d);
      g_odom.update({d.accel.x, d.accel.y, d.accel.z},
                    {d.gyro.x, d.gyro.y, d.gyro.z},
                    dt_sec);
      ++g_hz_count;
    }
  }

  uint32_t now_ms = millis();
  if (now_ms - g_hz_window_ms >= 1000) {
    g_imu_hz = static_cast<uint16_t>(g_hz_count);
    g_hz_count = 0;
    g_hz_window_ms = now_ms;
  }

  if (now_ms - g_last_trail_ms >= kTrailPeriodMs) {
    g_last_trail_ms = now_ms;
    pushTrailPoint(g_odom.position());
  }

  if (now_ms - g_last_ui_ms >= kUiPeriodMs) {
    g_last_ui_ms = now_ms;
    drawPosePanel();
    drawTrajectoryPanel();
    drawBars();
  }

  if (now_ms - g_last_serial_ms >= kSerialPeriodMs) {
    g_last_serial_ms = now_ms;
    const odom::Vec3 p = g_odom.position();
    const odom::EulerDeg e = g_odom.eulerDeg();
    const odom::Quat q = g_odom.orientation();
    Serial.printf(
        "[odom] t=%lu pos=(%.3f,%.3f,%.3f) rpy=(%.1f,%.1f,%.1f) q=(%.3f,%.3f,%.3f,%.3f) zupt=%d hz=%u\n",
        static_cast<unsigned long>(now_ms),
        p.x, p.y, p.z,
        e.roll, e.pitch, e.yaw,
        q.w, q.x, q.y, q.z,
        g_odom.zuptActive() ? 1 : 0,
        static_cast<unsigned>(g_imu_hz));
  }
}
