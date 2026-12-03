import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_gen/gen_l10n/app_localizations.dart';

import '../db/database_helper.dart';
import '../models/daily_log_entry.dart';
import '../services/ad_service.dart';
import '../services/tts_service.dart';
import '../theme/app_colors.dart';
import 'home_screen.dart';

/// 앱 시작 인사 화면: 로고 + 인사 문구(페이드인) + 인사 TTS.
///
/// 흐름: 인사 TTS가 끝나거나(또는 화면 탭 / 건너뛰기) → 전면 광고(대상일 때만, 닫힐 때까지
/// 대기) → 홈. 광고가 뜨기 직전 TTS와 애니메이션을 멈추고, 광고가 닫히면 인사를 다시
/// 시작하지 않고 바로 홈으로 간다. 광고 빈도 제한·로드 타임아웃은 [AdService]가 맡는다.
class GreetingScreen extends StatefulWidget {
  const GreetingScreen({super.key});

  @override
  State<GreetingScreen> createState() => _GreetingScreenState();
}

class _GreetingScreenState extends State<GreetingScreen> with SingleTickerProviderStateMixin {
  late final AnimationController _fade = AnimationController(
    vsync: this,
    duration: const Duration(milliseconds: 800),
  )..forward();

  /// 다음 단계(광고 → 홈)로 넘어가기 시작했는지. TTS 완료·탭·건너뛰기가 겹쳐도
  /// 광고와 화면 이동은 한 번만 일어난다.
  bool _leaving = false;
  bool _greetingStarted = false;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    // AppLocalizations가 필요해 initState 대신 여기서 한 번만 시작한다.
    if (_greetingStarted) return;
    _greetingStarted = true;
    unawaited(_playGreetingThenLeave(AppLocalizations.of(context)!.greetingMessage));
  }

  @override
  void dispose() {
    _fade.dispose();
    super.dispose();
  }

  Future<void> _playGreetingThenLeave(String greeting) async {
    try {
      await _playGreetingTts(greeting);
    } catch (_) {
      // 음성은 부가 기능이므로 실패해도 다음 단계로 넘어간다.
    }
    await _leave();
  }

  /// 여러 조건이 맞아도 음성이 겹치지 않도록 하나만 읽는다: 저녁인데 운동 기록이
  /// 없으면 운동 리마인더, 어제까지 3일 이상 연속 기록이면 스트릭 축하, 아니면 화면의
  /// 인사 문구. 음성 안내가 꺼져 있으면 TtsService가 바로 반환한다.
  Future<void> _playGreetingTts(String greeting) async {
    final now = DateTime.now();
    final today = DateTime(now.year, now.month, now.day);

    if (now.hour >= 18) {
      final logs = await DatabaseHelper.instance.getLogsForDate(today);
      if (_leaving) return;
      if (!logs.any((e) => e.type == LogType.exercise)) {
        await TtsService.instance.speak(TtsCategory.exerciseReminder);
        return;
      }
    }

    // "오늘"은 아직 진행 중이라 스트릭에 포함하지 않고, 어제까지 연속 기록만 본다.
    final streak = await DatabaseHelper.instance
        .getStreakDaysEndingOn(today.subtract(const Duration(days: 1)));
    if (_leaving) return;
    if (streak >= 3) {
      await TtsService.instance.speak(TtsCategory.streak);
      return;
    }

    await TtsService.instance.speakText(greeting);
  }

  Future<void> _leave() async {
    if (_leaving) return;
    _leaving = true;

    // 탭·건너뛰기로 들어온 경우 읽던 인사를 끊고, 광고가 떠 있는 동안 애니메이션도 멈춘다.
    _fade.stop();
    await TtsService.instance.stop();
    await AdService.instance.showColdStartInterstitial(
      onBeforeShow: TtsService.instance.stop,
    );

    if (!mounted) return;
    Navigator.of(context).pushReplacement(
      PageRouteBuilder(
        pageBuilder: (_, __, ___) => const HomeScreen(),
        transitionsBuilder: (_, animation, __, child) => FadeTransition(opacity: animation, child: child),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final l10n = AppLocalizations.of(context)!;
    return Scaffold(
      body: GestureDetector(
        behavior: HitTestBehavior.opaque,
        onTap: _leave,
        child: SafeArea(
          child: Stack(
            children: [
              Center(
                child: FadeTransition(
                  opacity: _fade,
                  child: Padding(
                    padding: const EdgeInsets.symmetric(horizontal: 32),
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        ClipRRect(
                          borderRadius: BorderRadius.circular(24),
                          child: Image.asset('assets/icon/icon.png', width: 112, height: 112),
                        ),
                        const SizedBox(height: 28),
                        Text(
                          l10n.greetingMessage,
                          textAlign: TextAlign.center,
                          style: const TextStyle(
                            fontSize: 22,
                            fontWeight: FontWeight.w600,
                            color: AppColors.statsGray,
                          ),
                        ),
                      ],
                    ),
                  ),
                ),
              ),
              PositionedDirectional(
                top: 8,
                end: 8,
                child: TextButton(
                  onPressed: _leave,
                  child: Text(l10n.greetingSkip),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
