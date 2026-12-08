#pragma once

#include <cmath>
#include <cstdint>

namespace odom {

constexpr float kGravityMps2 = 9.80665f;
constexpr float kDegToRad = 0.017453292519943295f;
constexpr float kRadToDeg = 57.29577951308232f;

struct Vec3 {
  float x;
  float y;
  float z;
};

struct Quat {
  float w;
  float x;
  float y;
  float z;
};

struct EulerDeg {
  float roll;
  float pitch;
  float yaw;
};

inline float norm3(const Vec3& v) {
  return std::sqrt(v.x * v.x + v.y * v.y + v.z * v.z);
}

inline Quat normalizeQuat(Quat q) {
  float n = std::sqrt(q.w * q.w + q.x * q.x + q.y * q.y + q.z * q.z);
  if (n < 1e-8f) {
    return {1.0f, 0.0f, 0.0f, 0.0f};
  }
  float inv = 1.0f / n;
  return {q.w * inv, q.x * inv, q.y * inv, q.z * inv};
}

// Rotate a body-frame vector into the world frame: q * (0, v) * q_conj
inline Vec3 rotateBodyToWorld(const Quat& q, const Vec3& v) {
  float tx = 2.0f * (q.y * v.z - q.z * v.y);
  float ty = 2.0f * (q.z * v.x - q.x * v.z);
  float tz = 2.0f * (q.x * v.y - q.y * v.x);
  return {
      v.x + q.w * tx + (q.y * tz - q.z * ty),
      v.y + q.w * ty + (q.z * tx - q.x * tz),
      v.z + q.w * tz + (q.x * ty - q.y * tx),
  };
}

inline EulerDeg quatToEulerDeg(const Quat& q) {
  float sinr_cosp = 2.0f * (q.w * q.x + q.y * q.z);
  float cosr_cosp = 1.0f - 2.0f * (q.x * q.x + q.y * q.y);
  float roll = std::atan2(sinr_cosp, cosr_cosp) * kRadToDeg;

  float sinp = 2.0f * (q.w * q.y - q.z * q.x);
  float pitch = (std::fabs(sinp) >= 1.0f)
                    ? std::copysign(90.0f, sinp)
                    : std::asin(sinp) * kRadToDeg;

  float siny_cosp = 2.0f * (q.w * q.z + q.x * q.y);
  float cosy_cosp = 1.0f - 2.0f * (q.y * q.y + q.z * q.z);
  float yaw = std::atan2(siny_cosp, cosy_cosp) * kRadToDeg;
  return {roll, pitch, yaw};
}

// 6-DoF inertial odometry combining Madgwick AHRS, gravity subtraction,
// Zero-Velocity Updates (ZUPT), and trapezoidal double integration.
class ImuOdometry6DoF {
 public:
  void resetPose() {
    vel_ = {};
    pos_ = {};
    prev_lin_acc_ = {};
    zupt_streak_ = 0;
    zupt_active_ = true;
  }

  void setCalibration(const Vec3& gyro_bias_dps, const Vec3& rest_accel_g) {
    gyro_bias_dps_ = gyro_bias_dps;
    float g_mag = norm3(rest_accel_g);
    rest_gravity_g_ = (g_mag > 0.5f && g_mag < 1.5f) ? g_mag : 1.0f;

    // Align initial orientation to resting gravity vector [0, 0, +1] in world frame
    if (g_mag > 1e-4f) {
      Vec3 a = {rest_accel_g.x / g_mag, rest_accel_g.y / g_mag, rest_accel_g.z / g_mag};
      // Shortest-arc quaternion from body accel direction a to world +Z (0, 0, 1)
      float dot = a.z;
      if (dot < -0.9999f) {
        q_ = {0.0f, 1.0f, 0.0f, 0.0f};
      } else {
        // cross(a, (0,0,1)) = (a.y, -a.x, 0)
        q_ = normalizeQuat({1.0f + dot, a.y, -a.x, 0.0f});
      }
    } else {
      q_ = {1.0f, 0.0f, 0.0f, 0.0f};
    }
    resetPose();
  }

  void update(const Vec3& accel_g, const Vec3& gyro_dps, float dt_sec) {
    if (dt_sec <= 0.0f || dt_sec > 0.1f) {
      return;
    }

    Vec3 gyro_corr_dps = {
        gyro_dps.x - gyro_bias_dps_.x,
        gyro_dps.y - gyro_bias_dps_.y,
        gyro_dps.z - gyro_bias_dps_.z,
    };
    Vec3 gyro_rad = {
        gyro_corr_dps.x * kDegToRad,
        gyro_corr_dps.y * kDegToRad,
        gyro_corr_dps.z * kDegToRad,
    };

    float acc_mag = norm3(accel_g);
    float gyro_mag_dps = norm3(gyro_corr_dps);

    // Raise Madgwick accel correction slightly when near 1g stationary
    bool near_1g = std::fabs(acc_mag - rest_gravity_g_) < 0.08f;
    float beta = (near_1g && gyro_mag_dps < 5.0f) ? 0.18f : 0.06f;
    madgwickUpdate(gyro_rad, accel_g, beta, dt_sec);

    // Rotate acceleration to world frame and subtract resting gravity
    Vec3 world_g = rotateBodyToWorld(q_, accel_g);
    Vec3 lin_acc = {
        world_g.x * kGravityMps2,
        world_g.y * kGravityMps2,
        (world_g.z - rest_gravity_g_) * kGravityMps2,
    };

    // Deadband small MEMS accelerometer noise
    auto deadband = [](float v, float thresh) { return (std::fabs(v) < thresh) ? 0.0f : v; };
    lin_acc.x = deadband(lin_acc.x, 0.08f);
    lin_acc.y = deadband(lin_acc.y, 0.08f);
    lin_acc.z = deadband(lin_acc.z, 0.10f);
    last_lin_acc_ = lin_acc;

    // ZUPT stationary detection
    bool still_now = (gyro_mag_dps < 2.8f) &&
                     (std::fabs(acc_mag - rest_gravity_g_) < 0.04f) &&
                     (norm3(lin_acc) < 0.25f);
    if (still_now) {
      if (zupt_streak_ < 255) {
        ++zupt_streak_;
      }
    } else {
      zupt_streak_ = 0;
    }
    zupt_active_ = (zupt_streak_ >= 10);

    if (zupt_active_) {
      vel_ = {};
      prev_lin_acc_ = {};
      // Gently track gyro bias drift while stationary
      constexpr float kBiasAlpha = 0.002f;
      gyro_bias_dps_.x += kBiasAlpha * gyro_corr_dps.x;
      gyro_bias_dps_.y += kBiasAlpha * gyro_corr_dps.y;
      gyro_bias_dps_.z += kBiasAlpha * gyro_corr_dps.z;
      return;
    }

    // Trapezoidal velocity integration + light damping to curb residual drift
    Vec3 next_vel = {
        vel_.x + 0.5f * (prev_lin_acc_.x + lin_acc.x) * dt_sec,
        vel_.y + 0.5f * (prev_lin_acc_.y + lin_acc.y) * dt_sec,
        vel_.z + 0.5f * (prev_lin_acc_.z + lin_acc.z) * dt_sec,
    };
    float damp = std::exp(-0.35f * dt_sec);
    next_vel.x *= damp;
    next_vel.y *= damp;
    next_vel.z *= damp;

    pos_.x += 0.5f * (vel_.x + next_vel.x) * dt_sec;
    pos_.y += 0.5f * (vel_.y + next_vel.y) * dt_sec;
    pos_.z += 0.5f * (vel_.z + next_vel.z) * dt_sec;

    vel_ = next_vel;
    prev_lin_acc_ = lin_acc;
  }

  Quat orientation() const { return q_; }
  EulerDeg eulerDeg() const { return quatToEulerDeg(q_); }
  Vec3 position() const { return pos_; }
  Vec3 velocity() const { return vel_; }
  Vec3 linearAccel() const { return last_lin_acc_; }
  Vec3 gyroBiasDps() const { return gyro_bias_dps_; }
  bool zuptActive() const { return zupt_active_; }

 private:
  void madgwickUpdate(const Vec3& g_rad, const Vec3& a, float beta, float dt) {
    float q0 = q_.w, q1 = q_.x, q2 = q_.y, q3 = q_.z;

    float qDot1 = 0.5f * (-q1 * g_rad.x - q2 * g_rad.y - q3 * g_rad.z);
    float qDot2 = 0.5f * (q0 * g_rad.x + q2 * g_rad.z - q3 * g_rad.y);
    float qDot3 = 0.5f * (q0 * g_rad.y - q1 * g_rad.z + q3 * g_rad.x);
    float qDot4 = 0.5f * (q0 * g_rad.z + q1 * g_rad.y - q2 * g_rad.x);

    float norm_a = norm3(a);
    if (norm_a > 1e-4f) {
      float inv_a = 1.0f / norm_a;
      float ax = a.x * inv_a;
      float ay = a.y * inv_a;
      float az = a.z * inv_a;

      float _2q0 = 2.0f * q0;
      float _2q1 = 2.0f * q1;
      float _2q2 = 2.0f * q2;
      float _2q3 = 2.0f * q3;
      float _4q0 = 4.0f * q0;
      float _4q1 = 4.0f * q1;
      float _4q2 = 4.0f * q2;
      float _8q1 = 8.0f * q1;
      float _8q2 = 8.0f * q2;
      float q0q0 = q0 * q0;
      float q1q1 = q1 * q1;
      float q2q2 = q2 * q2;
      float q3q3 = q3 * q3;

      float s0 = _4q0 * q2q2 + _2q2 * ax + _4q0 * q1q1 - _2q1 * ay;
      float s1 = _4q1 * q3q3 - _2q3 * ax + 4.0f * q0q0 * q1 - _2q0 * ay - _4q1 + _8q1 * q1q1 + _8q1 * q2q2 + _4q1 * az;
      float s2 = 4.0f * q0q0 * q2 + _2q0 * ax + _4q2 * q3q3 - _2q3 * ay - _4q2 + _8q2 * q1q1 + _8q2 * q2q2 + _4q2 * az;
      float s3 = 4.0f * q1q1 * q3 - _2q1 * ax + 4.0f * q2q2 * q3 - _2q2 * ay;

      float norm_s = std::sqrt(s0 * s0 + s1 * s1 + s2 * s2 + s3 * s3);
      if (norm_s > 1e-6f) {
        float inv_s = 1.0f / norm_s;
        qDot1 -= beta * s0 * inv_s;
        qDot2 -= beta * s1 * inv_s;
        qDot3 -= beta * s2 * inv_s;
        qDot4 -= beta * s3 * inv_s;
      }
    }

    q0 += qDot1 * dt;
    q1 += qDot2 * dt;
    q2 += qDot3 * dt;
    q3 += qDot4 * dt;
    q_ = normalizeQuat({q0, q1, q2, q3});
  }

  Quat q_ = {1.0f, 0.0f, 0.0f, 0.0f};
  Vec3 vel_{};
  Vec3 pos_{};
  Vec3 prev_lin_acc_{};
  Vec3 last_lin_acc_{};
  Vec3 gyro_bias_dps_{};
  float rest_gravity_g_ = 1.0f;
  uint8_t zupt_streak_ = 0;
  bool zupt_active_ = true;
};

}  // namespace odom
