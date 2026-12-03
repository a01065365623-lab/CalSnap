import 'dart:async';

import 'package:google_mobile_ads/google_mobile_ads.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../config/ad_config.dart';

/// AdMob 초기화 + 전면 광고 노출 빈도 제한.
///
/// 전면 광고 규칙:
/// - 시작 인사 화면 → 전면 광고 → 홈 순서로, 콜드 스타트당 최대 한 번만 노출한다.
/// - 온보딩 직후 첫 실행(콜드 스타트 1회차)에는 노출하지 않는다.
/// - 그 이후 콜드 스타트부터는 마지막 노출로부터 [_minInterval] 이상 지났을 때만 노출한다.
/// - 광고 로드/노출에 실패해도 예외를 던지지 않고 조용히 넘어간다(앱 흐름에 영향 없음).
class AdService {
  AdService._internal();
  static final AdService instance = AdService._internal();

  static const _keyLastShownAt = 'interstitial_last_shown_at_millis';
  static const _keyColdStartCount = 'ad_cold_start_count';
  static const Duration _minInterval = Duration(minutes: 3);
  static const Duration _loadTimeout = Duration(seconds: 3);

  bool _initialized = false;

  Future<void> initialize() async {
    if (_initialized) return;
    try {
      await MobileAds.instance.initialize();
      _initialized = true;
    } catch (_) {
      // 초기화 실패해도(예: 네트워크 없음) 앱 실행 자체를 막지 않는다.
    }
  }

  /// 이번 프로세스(콜드 스타트)에서 시작 전면 광고 흐름을 이미 탔는지. 인사 화면의
  /// 건너뛰기·탭·TTS 완료가 겹치거나 화면이 다시 만들어져도 광고는 한 번만 뜬다.
  bool _coldStartAdHandled = false;
  int? _coldStartCount;

  /// main()에서 앱 실행마다 한 번 호출한다. 온보딩 직후 첫 실행이 1회차다.
  Future<void> recordColdStart() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      final count = (prefs.getInt(_keyColdStartCount) ?? 0) + 1;
      await prefs.setInt(_keyColdStartCount, count);
      _coldStartCount = count;
    } catch (_) {}
  }

  /// [timeout] 안에 로드되지 않으면 null. 늦게 로드된 광고는 보여주지 않고 바로 버린다.
  Future<InterstitialAd?> _loadInterstitial({required Duration timeout}) async {
    final completer = Completer<InterstitialAd?>();
    final timer = Timer(timeout, () {
      if (!completer.isCompleted) completer.complete(null);
    });
    try {
      await InterstitialAd.load(
        adUnitId: AdConfig.interstitialAdUnitId,
        request: const AdRequest(),
        adLoadCallback: InterstitialAdLoadCallback(
          onAdLoaded: (ad) {
            if (completer.isCompleted) {
              ad.dispose();
            } else {
              completer.complete(ad);
            }
          },
          onAdFailedToLoad: (error) {
            if (!completer.isCompleted) completer.complete(null);
          },
        ),
      );
    } catch (_) {
      if (!completer.isCompleted) completer.complete(null);
    }
    final ad = await completer.future;
    timer.cancel();
    return ad;
  }

  /// 시작 인사 화면이 홈으로 넘어가기 직전에 호출하고, 반환될 때까지 기다린다.
  /// - 빈도 제한(2번째 콜드 스타트부터, 마지막 노출 후 [_minInterval])을 통과하면
  ///   광고를 최대 3초 로드해 보여주고, 광고가 닫히거나 표시에 실패하면 반환한다.
  /// - 대상이 아니거나, 이미 이번 실행에서 처리했거나, 로드 실패·타임아웃이면 즉시 반환한다.
  /// [onBeforeShow]는 광고가 실제로 뜨기 직전에 불린다(인사 TTS·애니메이션 정지용).
  Future<void> showColdStartInterstitial({Future<void> Function()? onBeforeShow}) async {
    if (_coldStartAdHandled) return;
    _coldStartAdHandled = true;
    try {
      // 온보딩 직후 첫 실행(1회차)에는 노출하지 않는다.
      if ((_coldStartCount ?? 0) <= 1) return;

      final prefs = await SharedPreferences.getInstance();
      final lastShownMillis = prefs.getInt(_keyLastShownAt);
      if (lastShownMillis != null) {
        final elapsed = DateTime.now().difference(DateTime.fromMillisecondsSinceEpoch(lastShownMillis));
        if (elapsed < _minInterval) return;
      }

      await initialize();
      final ad = await _loadInterstitial(timeout: _loadTimeout);
      if (ad == null) return;

      final closed = Completer<void>();
      ad.fullScreenContentCallback = FullScreenContentCallback(
        onAdDismissedFullScreenContent: (ad) {
          ad.dispose();
          if (!closed.isCompleted) closed.complete();
        },
        onAdFailedToShowFullScreenContent: (ad, error) {
          ad.dispose();
          if (!closed.isCompleted) closed.complete();
        },
      );
      if (onBeforeShow != null) await onBeforeShow();
      try {
        await ad.show();
      } catch (_) {
        ad.dispose();
        return;
      }
      await prefs.setInt(_keyLastShownAt, DateTime.now().millisecondsSinceEpoch);
      await closed.future;
    } catch (_) {
      // 광고 실패는 앱 흐름과 무관하게 조용히 무시한다(바로 홈으로 간다).
    }
  }
}
