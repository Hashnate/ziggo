import 'dart:async';

import 'package:audioplayers/audioplayers.dart';
import 'package:flutter/widgets.dart';

import 'fcm_service.dart';

/// Rings the order bell while a restaurant or market stall has orders waiting
/// for Accept or Reject, as on PickMe. It plays only while the app is on
/// screen: in the background the push notification (its own channel and tone)
/// and the server's once-a-minute reminders do the ringing.
class MerchantOrderAlert with WidgetsBindingObserver {
  MerchantOrderAlert._();
  static final MerchantOrderAlert instance = MerchantOrderAlert._();

  /// Matches the server: food orders are auto-cancelled after 5 minutes, and
  /// market orders stop being reminded then.
  static const Duration ringFor = Duration(minutes: 5);

  /// An order placed longer ago than this (e.g. a market order left pending
  /// overnight) doesn't start ringing again when the app is reopened.
  static const Duration _tooOld = Duration(minutes: 30);

  /// Length of order_alert.caf. On iOS a push that arrives while the app is
  /// open still plays it, so the in-app bell waits instead of doubling it.
  static const Duration _systemToneLength = Duration(seconds: 20);

  final AudioPlayer _player = AudioPlayer();
  final Set<String> _attached = {};
  final Map<String, List<Map<String, dynamic>>> _pending = {};
  final Map<String, DateTime> _firstSeen = {};
  bool _observing = false;
  bool _ringing = false;
  DateTime? _quietUntil;
  Timer? _recheck;

  /// A merchant home screen for [source] ('food' or 'market') is showing.
  void attach(String source) {
    if (!_observing) {
      WidgetsBinding.instance.addObserver(this);
      _observing = true;
    }
    _attached.add(source);
    _sync();
  }

  /// The home screen is gone (logout): stop ringing for [source].
  void detach(String source) {
    _attached.remove(source);
    _pending.remove(source);
    _sync();
  }

  /// The orders still waiting for Accept / Reject, after every refresh.
  void update(String source, List<Map<String, dynamic>> pending) {
    final hadWaiting = _pending.values.any((l) => l.isNotEmpty);
    _pending[source] = pending;
    if (hadWaiting && _pending.values.every((l) => l.isEmpty)) {
      unawaited(FcmService.instance.clearMerchantOrderNotifications());
    }
    _sync();
  }

  /// iOS: the system is already playing the tone for a push.
  void yieldToSystemSound() {
    _quietUntil = DateTime.now().add(_systemToneLength);
    _sync();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      unawaited(FcmService.instance.clearMerchantOrderNotifications());
    }
    _sync();
  }

  bool get _onScreen {
    final state = WidgetsBinding.instance.lifecycleState;
    return state == null || state == AppLifecycleState.resumed;
  }

  /// When the last waiting order stops ringing, or null if none rings now.
  DateTime? _ringsUntil(DateTime now) {
    DateTime? latest;
    final seen = <String>{};
    for (final source in _attached) {
      for (final order in _pending[source] ?? const <Map<String, dynamic>>[]) {
        final key = '$source:${order['id']}';
        seen.add(key);
        final placed = _placedAt(order);
        if (placed != null && now.difference(placed) > _tooOld) continue;
        final until = _firstSeen.putIfAbsent(key, () => now).add(ringFor);
        if (until.isAfter(now) && (latest == null || until.isAfter(latest))) {
          latest = until;
        }
      }
    }
    _firstSeen.removeWhere((key, _) => !seen.contains(key));
    return latest;
  }

  static DateTime? _placedAt(Map<String, dynamic> order) {
    final raw = order['created_at']?.toString();
    if (raw == null || raw.isEmpty) return null;
    final hasZone = raw.endsWith('Z') || RegExp(r'[+-]\d\d:?\d\d$').hasMatch(raw);
    return DateTime.tryParse(hasZone ? raw : '${raw}Z');
  }

  void _sync() {
    _recheck?.cancel();
    final now = DateTime.now();
    final until = _ringsUntil(now);
    final quiet = _quietUntil != null && now.isBefore(_quietUntil!);
    if (until != null && _onScreen && !quiet) {
      unawaited(_start());
    } else {
      unawaited(_stop());
    }
    if (until == null) return;
    final next = quiet && _quietUntil!.isBefore(until) ? _quietUntil! : until;
    _recheck = Timer(next.difference(now) + const Duration(milliseconds: 200), _sync);
  }

  Future<void> _start() async {
    if (_ringing) return;
    _ringing = true;
    try {
      await _player.setAudioContext(
        AudioContext(
          android: const AudioContextAndroid(
            isSpeakerphoneOn: true,
            stayAwake: true,
            contentType: AndroidContentType.music,
            usageType: AndroidUsageType.alarm,
            audioMode: AndroidAudioMode.normal,
          ),
          iOS: AudioContextIOS(
            category: AVAudioSessionCategory.playback,
            options: const {AVAudioSessionOptions.duckOthers},
          ),
        ),
      );
    } catch (_) {}
    try {
      await _player.setReleaseMode(ReleaseMode.loop);
      await _player.setVolume(1.0);
      await _player.play(AssetSource('sounds/order_alert.mp3'));
    } catch (_) {
      _ringing = false;
      return;
    }
    if (!_ringing) {
      try {
        await _player.stop();
      } catch (_) {}
    }
  }

  Future<void> _stop() async {
    if (!_ringing) return;
    _ringing = false;
    try {
      await _player.stop();
    } catch (_) {}
  }
}
