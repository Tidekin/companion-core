import 'dart:convert';
import 'dart:math';
import 'dart:typed_data';

import 'package:cryptography/cryptography.dart';

/// An image the owner attaches to a message, exactly as it will be sent.
typedef OutgoingImage = ({Uint8List bytes, String mimeType});

/// Core's per-message limits for attached images.
const maxImagesPerMessage = 4;
const maxImageBytes = 4000000;
const maxImagesTotalBytes = 12 * 1024 * 1024;

/// The signed projection of a message with images; mirrors Core's `image_rich`.
Map<String, dynamic>? imageRich(String text, List<String> sha256) {
  if (sha256.isEmpty) return null;
  final offset = text.trim().isEmpty ? 0 : 1;
  return {
    'version': 'references_v1',
    'coverage': 'PARTIAL',
    'segment_count': offset + sha256.length,
    'owner_text_positions': offset == 1 ? [0] : <int>[],
    'segments': [
      for (final (slot, hash) in sha256.indexed)
        {
          'index': offset + slot,
          'type': 'image',
          'actor': 'UNVERIFIED',
          'coverage': 'UNREAD',
          'slot': slot,
          'source_sha256': hash,
        },
    ],
  };
}

String randomId() {
  final random = Random.secure();
  return hexBytes(List<int>.generate(16, (_) => random.nextInt(256)));
}

String hexBytes(List<int> bytes) =>
    bytes.map((byte) => byte.toRadixString(16).padLeft(2, '0')).join();

Object? sortedJson(Object? value) {
  if (value is Map) {
    final keys = value.keys.cast<String>().toList()..sort();
    return {for (final key in keys) key: sortedJson(value[key])};
  }
  if (value is List) return value.map(sortedJson).toList();
  return value;
}

Uint8List canonicalBytes(Object? value) =>
    Uint8List.fromList(utf8.encode(jsonEncode(sortedJson(value))));

Future<String> digest(Object? value) async =>
    hexBytes((await Sha256().hash(canonicalBytes(value))).bytes);

String captureTime(DateTime value) {
  final utc = value.toUtc();
  String two(int part) => part.toString().padLeft(2, '0');
  final micros = utc.millisecond * 1000 + utc.microsecond;
  final fraction = micros == 0 ? '' : '.${micros.toString().padLeft(6, '0')}';
  return '${utc.year.toString().padLeft(4, '0')}-${two(utc.month)}-${two(utc.day)}'
      'T${two(utc.hour)}:${two(utc.minute)}:${two(utc.second)}$fraction+00:00';
}

Uri coreOrigin(String value) {
  final uri = Uri.parse(value.trim());
  if (uri.scheme != 'https' ||
      uri.host.isEmpty ||
      uri.userInfo.isNotEmpty ||
      uri.hasQuery ||
      uri.hasFragment ||
      (uri.path.isNotEmpty && uri.path != '/') ||
      uri.port < 1 ||
      uri.port > 65535) {
    throw const FormatException('请填写 HTTPS 根地址，不含路径、账号或参数。');
  }
  return Uri.parse(uri.origin);
}

class BotProfile {
  const BotProfile({
    required this.id,
    required this.name,
    required this.endpoint,
    this.backend = 'core',
  });
  final String id;
  final String name;
  final Uri endpoint;
  final String backend;
  @override
  bool operator ==(Object other) =>
      other is BotProfile &&
      other.id == id &&
      other.name == name &&
      other.endpoint == endpoint &&
      other.backend == backend;
  @override
  int get hashCode => Object.hash(id, name, endpoint, backend);
}

/// An earlier message a reply answers; Core sends only its id.
class ChatQuote {
  const ChatQuote({this.eventId, this.messageId});

  /// The owner's message (a turn id).
  final String? eventId;

  /// One of the companion's earlier replies.
  final String? messageId;
  static ChatQuote? fromJson(Object? value) {
    if (value is! Map) return null;
    final eventId = value['event_id'];
    final messageId = value['message_id'];
    if (eventId is String) return ChatQuote(eventId: eventId);
    if (messageId is String) return ChatQuote(messageId: messageId);
    return null;
  }
}

class ChatReply {
  const ChatReply({
    required this.id,
    required this.text,
    required this.state,
    this.quote,
    this.sticker = false,
    this.contentErased = false,
    this.createdAt,
  });
  final String id;
  final String text;
  final String state;

  /// When Core created the reply; shown on the first bubble.
  final DateTime? createdAt;
  final ChatQuote? quote;

  /// The reply carries a meme; its bytes are fetched through the session.
  final bool sticker;
  final bool contentErased;
  factory ChatReply.fromJson(Map<String, dynamic> value) => ChatReply(
    id: value['message_id'] as String,
    text: value['text'] as String,
    state: value['state'] as String,
    quote: ChatQuote.fromJson(value['quote']),
    sticker: value['sticker'] == true,
    contentErased: value['content_erased'] == true,
    createdAt: switch (value['created_at']) {
      final String at => DateTime.tryParse(at),
      _ => null,
    },
  );
}

class ChatTurn {
  const ChatTurn({
    required this.id,
    required this.sequence,
    required this.text,
    required this.createdAt,
    required this.state,
    required this.replies,
    this.redacted = false,
    this.uncertain = false,
    this.error,
    this.preview,
    this.proactive = false,
    this.canReplyNow = false,
    this.images = const [],
  });
  final String id;
  final int sequence;

  /// Slots of the images attached to the owner's message, in order.
  final List<int> images;

  /// The companion wrote first; there is no owner message in this item.
  final bool proactive;
  final bool canReplyNow;
  final String text;
  final DateTime createdAt;
  final String state;
  final bool redacted;
  final bool uncertain;
  final String? error;
  final List<ChatReply> replies;
  final ChatPreview? preview;
  factory ChatTurn.fromJson(Map<String, dynamic> value) => ChatTurn(
    id: value['event_id'] as String,
    sequence: value['sequence'] as int,
    text: value['text'] as String,
    createdAt: DateTime.parse(value['created_at'] as String),
    state: value['state'] as String,
    redacted: value['redacted'] as bool,
    uncertain: value['uncertain'] as bool? ?? false,
    proactive: value['kind'] == 'proactive',
    canReplyNow: value['can_reply_now'] == true,
    images: List.unmodifiable([
      for (final item in (value['images'] as List? ?? const []))
        if (item is Map && item['slot'] is int) item['slot'] as int,
    ]),
    error: value['error'] as String?,
    preview: value['preview'] is Map
        ? ChatPreview.fromJson(
            Map<String, dynamic>.from(value['preview'] as Map),
          )
        : null,
    replies: List.unmodifiable(
      (value['replies'] as List).map(
        (r) => ChatReply.fromJson(Map<String, dynamic>.from(r as Map)),
      ),
    ),
  );
}

class ChatPreview {
  const ChatPreview(this.version, this.text, this.state);
  final int version;
  final String text;
  final String state;
  factory ChatPreview.fromJson(Map<String, dynamic> value) => ChatPreview(
    value['version'] as int,
    value['text'] as String,
    value['state'] as String,
  );
}

/// Lightweight display state. A moment target is "post" or the parent post's id.
typedef QueuedMessage = ({
  String requestId,
  String text,
  int imageCount,
  String? eventId,
  bool admitted,
  String? error,
  String? momentTarget,
});

class PendingMessage {
  const PendingMessage({
    required this.requestId,
    required this.text,
    required this.packet,
    this.eventId,
    this.admitted = false,
    this.error,
  });
  final String requestId;
  final String text;
  final Map<String, dynamic> packet;
  final String? eventId;
  final bool admitted;
  final String? error;

  QueuedMessage get summary {
    final moment = packet['moment'] as Map?;
    return (
      requestId: requestId,
      text: text,
      imageCount: (packet['images'] as List?)?.length ?? 0,
      eventId: eventId,
      admitted: admitted,
      error: error,
      momentTarget: moment?['kind'] == 'post'
          ? 'post'
          : moment?['moment_id'] as String?,
    );
  }

  List<OutgoingImage> get attachments => [
    for (final item in (packet['images'] as List? ?? const []))
      (
        bytes: base64Decode(item['data_base64'] as String),
        mimeType: item['mime_type'] as String,
      ),
  ];

  /// The attached image bytes, for showing the message before Core has it.
  List<Uint8List> get images => [
    for (final item in (packet['images'] as List? ?? const []))
      if (item is Map && item['data_base64'] is String)
        base64Decode(item['data_base64'] as String),
  ];
}

class BackendError implements Exception {
  const BackendError(this.code, {this.status});
  final String code;
  final int? status;
  bool get rejected => {400, 403, 409, 410, 413, 422}.contains(status);
  @override
  String toString() => code;
}

/// The companion's own display profile as committed by Core. `revision` orders
/// updates across devices; `displayName` is never an identity key.
class CompanionProfile {
  const CompanionProfile({
    required this.companionId,
    required this.revision,
    required this.displayName,
    required this.autoName,
    required this.autoAvatar,
    required this.settingsRevision,
    required this.selfUpdateEnabled,
    this.avatarAssetId,
    this.viewerAlias,
  });
  final String? companionId;
  final int revision;
  final String displayName;
  final String? avatarAssetId;
  final bool autoName;
  final bool autoAvatar;
  final String? viewerAlias;
  final int settingsRevision;
  final bool selfUpdateEnabled;

  /// What the owner sees in lists and headers: their own alias first.
  String get shownName => viewerAlias ?? displayName;

  bool isNewerThan(CompanionProfile? other) =>
      other == null ||
      revision > other.revision ||
      revision == other.revision && settingsRevision > other.settingsRevision;

  factory CompanionProfile.fromJson(Map<String, dynamic> value) =>
      CompanionProfile(
        companionId: value['companion_id'] as String?,
        revision: value['revision'] as int,
        displayName: value['display_name'] as String,
        avatarAssetId: value['avatar_asset_id'] as String?,
        autoName: value['auto_name'] as bool? ?? true,
        autoAvatar: value['auto_avatar'] as bool? ?? true,
        viewerAlias: value['viewer_alias'] as String?,
        settingsRevision: value['settings_revision'] as int? ?? 0,
        selfUpdateEnabled: value['self_update_enabled'] as bool? ?? false,
      );
}

class ProfileChange {
  const ProfileChange({
    required this.changeId,
    required this.newRevision,
    required this.fields,
    required this.newName,
    required this.actorType,
    required this.createdAt,
    this.oldRevision,
    this.oldName,
    this.note,
    this.restoredFromChangeId,
    this.oldAvatarAssetId,
    this.newAvatarAssetId,
  });
  final String changeId;
  final int? oldRevision;
  final int newRevision;
  final String fields;
  final String? oldName;
  final String newName;
  final String actorType;
  final String? note;
  final String? restoredFromChangeId;
  final String? oldAvatarAssetId;
  final String? newAvatarAssetId;
  final DateTime createdAt;

  bool get initial => fields == 'initial';
  bool get nameChanged => fields == 'name' || fields == 'both';
  bool get avatarChanged => fields == 'avatar' || fields == 'both';

  /// Real source labels; demonstrations never pose as the companion.
  String get actorLabel => switch (actorType) {
    'companion' => '伙伴更新',
    'owner' => '你更新',
    _ => '系统调整',
  };

  factory ProfileChange.fromJson(Map<String, dynamic> value) => ProfileChange(
    changeId: value['change_id'] as String,
    oldRevision: value['old_revision'] as int?,
    newRevision: value['new_revision'] as int,
    fields: value['fields'] as String,
    oldName: value['old_name'] as String?,
    newName: value['new_name'] as String,
    actorType: value['actor_type'] as String,
    note: value['note'] as String?,
    restoredFromChangeId: value['restored_from_change_id'] as String?,
    oldAvatarAssetId: value['old_avatar_asset_id'] as String?,
    newAvatarAssetId: value['new_avatar_asset_id'] as String?,
    createdAt: DateTime.parse(value['created_at'] as String),
  );
}

/// One owner-only moment the companion posted; Core keeps the original wording.
class Moment {
  const Moment({
    required this.id,
    required this.text,
    required this.trigger,
    required this.createdAt,
    required this.liked,
    this.author = 'companion',
    this.imageSlots = const [],
    this.imagePending = false,
    this.commentCount = 0,
    this.yearsAgo,
  });
  final String id;
  final String text;
  final String trigger;
  final DateTime createdAt;
  final bool liked;

  /// `companion` for her posts, `owner` for the owner's own posts.
  final String author;
  final List<int> imageSlots;

  /// Her picture for this moment is still being drawn.
  final bool imagePending;
  final int commentCount;
  final int? yearsAgo;

  bool get mine => author == 'owner';

  Moment withLiked(bool value) => Moment(
    id: id,
    text: text,
    trigger: trigger,
    createdAt: createdAt,
    liked: value,
    author: author,
    imageSlots: imageSlots,
    imagePending: imagePending,
    commentCount: commentCount,
    yearsAgo: yearsAgo,
  );

  factory Moment.fromJson(Map<String, dynamic> value) => Moment(
    id: value['id'] as String,
    text: value['text'] as String,
    trigger: value['trigger'] as String? ?? 'LIFE',
    createdAt: DateTime.parse(value['created_at'] as String),
    liked: value['liked'] as bool? ?? false,
    author: value['author'] as String? ?? 'companion',
    imageSlots: [
      for (final slot in value['images'] as List? ?? []) slot as int,
    ],
    imagePending: value['image_pending'] as bool? ?? false,
    commentCount: value['comment_count'] as int? ?? 0,
    yearsAgo: value['years_ago'] as int?,
  );
}

/// One entry under a moment: the owner's comment or her reply.
class MomentComment {
  const MomentComment({required this.author, required this.text, this.id});
  final String author;
  final String text;
  final String? id;

  factory MomentComment.fromJson(Map<String, dynamic> value) => MomentComment(
    author: value['author'] as String,
    text: value['text'] as String,
    id: value['id'] as String?,
  );
}
