import 'package:flutter/foundation.dart' show ValueNotifier;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:uuid/uuid.dart';

import '../utils/bmr_calculator.dart';
import '../utils/unit_converter.dart';

class UserProfile {
  final Gender gender;
  final int age;
  final double heightCm;
  final double weightKg;

  const UserProfile({
    required this.gender,
    required this.age,
    required this.heightCm,
    required this.weightKg,
  });
}

/// 설정 화면의 음성 안내 읽기 속도 3단계.
///
/// [value]는 flutter_tts의 setSpeechRate에 넘기는 값이다. 0.5가 엔진의 기본 속도이며,
/// Android 플러그인은 이 값에 2를 곱해 TextToSpeech.setSpeechRate로 넘기므로
/// 0.33/0.4/0.5는 각각 약 0.66배/0.8배/1.0배가 된다. iOS(AVSpeechUtterance)도
/// 0.5가 기본 속도라 같은 값으로 비슷한 체감 속도가 난다.
/// 기본(보통)은 차분하게 들리도록 엔진 기본보다 느린 0.4로 둔다.
enum TtsSpeechRate {
  slow(0.33),
  normal(0.4),
  fast(0.5);

  const TtsSpeechRate(this.value);
  final double value;
}

/// 회원가입 없이 로컬(SharedPreferences)에만 저장되는 최소 프로필.
/// 온보딩 완료 여부, 임시 사용자 ID(UUID), 성별/나이/키/체중, 계산된 목표 칼로리/
/// 목표 수분 섭취량을 보관한다.
class UserProfileService {
  UserProfileService._internal();
  static final UserProfileService instance = UserProfileService._internal();

  static const _keyOnboardingComplete = 'onboarding_complete';
  static const _keyUserId = 'user_id';
  static const _keyGender = 'profile_gender';
  static const _keyAge = 'profile_age';
  static const _keyHeightCm = 'profile_height_cm';
  static const _keyWeightKg = 'profile_weight_kg';
  static const _keyGoalCalories = 'profile_goal_calories';
  static const _keyDailyWaterGoalMl = 'profile_daily_water_goal_ml';
  static const _keyUnitSystem = 'unit_system';
  static const _keyTtsEnabled = 'tts_enabled';
  static const _keyTtsSpeechRate = 'tts_speech_rate';
  static const _keyTtsVoiceName = 'tts_voice_name';
  static const _keyTtsVoiceLocale = 'tts_voice_locale';
  static const _keyAffiliateEnabled = 'affiliate_shopping_enabled';

  Future<bool> isOnboardingComplete() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getBool(_keyOnboardingComplete) ?? false;
  }

  /// 온보딩 마지막 단계에서 호출: 프로필 저장 + 임시 사용자 ID 발급 + 완료 플래그 설정.
  Future<void> completeOnboarding(UserProfile profile) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyUserId, const Uuid().v4());
    await saveProfile(profile);
    await prefs.setBool(_keyOnboardingComplete, true);
  }

  /// 성별/나이/키/체중을 저장한다.
  /// [goalCaloriesOverride]를 주면 그 값을 목표 칼로리로 그대로 저장하고(사용자가 직접 수정한 값),
  /// 생략하면 BMR 공식으로 계산한 값을 저장한다. [waterGoalMlOverride]도 같은 패턴으로
  /// 동작한다(생략 시 체중 × [defaultWaterGoalMlPerKg]로 계산).
  Future<void> saveProfile(
    UserProfile profile, {
    double? goalCaloriesOverride,
    double? waterGoalMlOverride,
  }) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyGender, profile.gender.name);
    await prefs.setInt(_keyAge, profile.age);
    await prefs.setDouble(_keyHeightCm, profile.heightCm);
    await prefs.setDouble(_keyWeightKg, profile.weightKg);
    await prefs.setDouble(
      _keyGoalCalories,
      goalCaloriesOverride ??
          calculateGoalCalories(
            gender: profile.gender,
            age: profile.age,
            heightCm: profile.heightCm,
            weightKg: profile.weightKg,
          ),
    );
    await prefs.setDouble(
      _keyDailyWaterGoalMl,
      waterGoalMlOverride ?? calculateWaterGoalMl(weightKg: profile.weightKg),
    );
  }

  Future<UserProfile?> getProfile() async {
    final prefs = await SharedPreferences.getInstance();
    final genderStr = prefs.getString(_keyGender);
    final age = prefs.getInt(_keyAge);
    final height = prefs.getDouble(_keyHeightCm);
    final weight = prefs.getDouble(_keyWeightKg);
    if (genderStr == null || age == null || height == null || weight == null) return null;
    return UserProfile(
      gender: Gender.values.byName(genderStr),
      age: age,
      heightCm: height,
      weightKg: weight,
    );
  }

  Future<double?> getGoalCalories() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getDouble(_keyGoalCalories);
  }

  Future<double?> getDailyWaterGoalMl() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getDouble(_keyDailyWaterGoalMl);
  }

  Future<String?> getUserId() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getString(_keyUserId);
  }

  Future<void> setUserId(String id) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyUserId, id);
  }

  /// 온보딩을 처음부터 다시 하도록 프로필 관련 데이터를 초기화한다. 임시 사용자 ID는
  /// 유지한다(completeOnboarding이 다음 온보딩 완료 시 어차피 새 ID를 발급하며,
  /// 단위 설정처럼 프로필과 무관한 값들도 그대로 둔다).
  Future<void> resetProfile() async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove(_keyOnboardingComplete);
    await prefs.remove(_keyGender);
    await prefs.remove(_keyAge);
    await prefs.remove(_keyHeightCm);
    await prefs.remove(_keyWeightKg);
    await prefs.remove(_keyGoalCalories);
    await prefs.remove(_keyDailyWaterGoalMl);
  }

  /// 화면 표시 단위(g/kg 미터법 vs oz/lb 야드파운드법). 저장은 항상 metric 기준으로
  /// 이루어지며, 이 설정은 화면에 보여줄 때 변환 여부만 결정한다. 기본값은 metric.
  Future<UnitSystem> getUnitSystem() async {
    final prefs = await SharedPreferences.getInstance();
    final value = prefs.getString(_keyUnitSystem);
    if (value == null) return UnitSystem.metric;
    return UnitSystem.values.byName(value);
  }

  Future<void> setUnitSystem(UnitSystem unit) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyUnitSystem, unit.name);
  }

  /// 상황별 TTS 격려 멘트 음성 안내 on/off. 기본값은 켜짐.
  Future<bool> getTtsEnabled() async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getBool(_keyTtsEnabled) ?? true;
  }

  Future<void> setTtsEnabled(bool enabled) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setBool(_keyTtsEnabled, enabled);
  }

  /// 음성 안내 읽기 속도(느리게/보통/빠르게). 기본값은 보통.
  Future<TtsSpeechRate> getTtsSpeechRate() async {
    final prefs = await SharedPreferences.getInstance();
    final name = prefs.getString(_keyTtsSpeechRate);
    return TtsSpeechRate.values.firstWhere(
      (r) => r.name == name,
      orElse: () => TtsSpeechRate.normal,
    );
  }

  Future<void> setTtsSpeechRate(TtsSpeechRate rate) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString(_keyTtsSpeechRate, rate.name);
  }

  /// 사용자가 고른 읽기 목소리. 고른 적이 없으면(자동) null.
  /// flutter_tts setVoice에 그대로 넘길 수 있게 {"name", "locale"} 형태로 돌려준다.
  Future<Map<String, String>?> getTtsVoice() async {
    final prefs = await SharedPreferences.getInstance();
    final name = prefs.getString(_keyTtsVoiceName);
    final locale = prefs.getString(_keyTtsVoiceLocale);
    if (name == null || locale == null) return null;
    return {'name': name, 'locale': locale};
  }

  /// [voice]가 null이면 자동(여성 음성 우선)으로 되돌린다.
  Future<void> setTtsVoice(Map<String, String>? voice) async {
    final prefs = await SharedPreferences.getInstance();
    final name = voice?['name'];
    final locale = voice?['locale'];
    if (name == null || locale == null) {
      await prefs.remove(_keyTtsVoiceName);
      await prefs.remove(_keyTtsVoiceLocale);
    } else {
      await prefs.setString(_keyTtsVoiceName, name);
      await prefs.setString(_keyTtsVoiceLocale, locale);
    }
  }

  /// 설정의 "제휴 쇼핑 추천 표시" 스위치. 켜져 있을 때만 음식 기록에 "관련 상품 보기"
  /// (쿠팡·네이버 등 제휴 링크) 버튼을 보여준다. 기본값은 켜짐. 버튼 위젯이 바로
  /// 반응하도록 값을 이 notifier에도 반영한다(앱 시작 시 [getAffiliateEnabled]로 로드).
  final ValueNotifier<bool> affiliateEnabled = ValueNotifier(true);

  Future<bool> getAffiliateEnabled() async {
    final prefs = await SharedPreferences.getInstance();
    final enabled = prefs.getBool(_keyAffiliateEnabled) ?? true;
    affiliateEnabled.value = enabled;
    return enabled;
  }

  Future<void> setAffiliateEnabled(bool enabled) async {
    final prefs = await SharedPreferences.getInstance();
    await prefs.setBool(_keyAffiliateEnabled, enabled);
    affiliateEnabled.value = enabled;
  }

  /// 저장된 체중이 있으면 그 값을, 없으면 [fallback]을 반환한다.
  /// (운동 화면 등에서 defaultWeightKg 하드코딩 대신 실제 체중을 쓰기 위함)
  Future<double> getWeightKgOrDefault(double fallback) async {
    final prefs = await SharedPreferences.getInstance();
    return prefs.getDouble(_keyWeightKg) ?? fallback;
  }
}
