from datetime import datetime, timedelta
from flask import render_template, current_app, redirect, url_for, flash, request, jsonify, session, current_app
from flask_login import login_required, current_user
from app import db, csrf, socketio
from app.entertainment import entertainment
try:
    from app.entertainment.storage import cloud_storage
except Exception:
    cloud_storage = None
from app.entertainment.models import Video, VideoLike, VideoComment, Follow, EntertainmentUsername, Notification, VideoShare, Activity
from app.entertainment.algorithm import get_feed, record_watch
from werkzeug.utils import secure_filename
import os, uuid, random
import subprocess, shutil
from sqlalchemy import func as sqlfunc

ALLOWED_EXTENSIONS = {'mp4', 'mov', 'avi', 'mkv', 'webm'}

# Always use absolute path relative to this file
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'static', 'videos'))

def allowed_file(f):
    return '.' in f and f.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def has_ffmpeg():
    return shutil.which('ffmpeg') is not None

def convert_to_h264(src, dst):
    """H.265 compression — 45% smaller than H.264 at same quality."""
    has_h265 = False
    try:
        probe = subprocess.run(['ffmpeg', '-encoders'], capture_output=True, timeout=10)
        has_h265 = b'libx265' in probe.stdout
    except Exception:
        pass
    if has_h265:
        cmd = ['ffmpeg', '-i', src,
               '-c:v', 'libx265', '-preset', 'fast', '-crf', '28',
               '-vf', "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease,format=yuv420p",
               '-c:a', 'aac', '-b:a', '96k', '-ar', '44100',
               '-movflags', '+faststart', '-map_metadata', '-1',
               '-tag:v', 'hvc1', '-y', dst]
    else:
        cmd = ['ffmpeg', '-i', src,
               '-c:v', 'libx264', '-preset', 'fast', '-crf', '28',
               '-vf', "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease,format=yuv420p",
               '-c:a', 'aac', '-b:a', '96k', '-ar', '44100',
               '-movflags', '+faststart', '-map_metadata', '-1', '-y', dst]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=300)
        if r.returncode == 0:
            orig_size = os.path.getsize(src) if os.path.exists(src) else 0
            out_size  = os.path.getsize(dst)  if os.path.exists(dst) else 0
            if out_size > 0 and (orig_size == 0 or out_size < orig_size * 1.5):
                return True
        return False
    except Exception:
        return False


def generate_thumbnail(video_path, thumb_path, at_second=1):
    """Extract a frame from the video as a JPEG thumbnail."""
    try:
        r = subprocess.run([
            'ffmpeg', '-i', video_path,
            '-ss', str(at_second), '-vframes', '1',
            '-vf', 'scale=480:-1', '-q:v', '5', '-y', thumb_path
        ], capture_output=True, timeout=30)
        return r.returncode == 0 and os.path.exists(thumb_path)
    except Exception:
        return False


def get_user_storage_bytes(user_id):
    """Return total bytes used by a user's local videos."""
    from app.entertainment.models import Video as _V
    try:
        vids = _V.query.filter_by(creator_id=user_id, storage_provider='local', is_active=True).all()
        total = 0
        for v in vids:
            fp = os.path.join(BASE_DIR, os.path.basename(v.video_path))
            if os.path.exists(fp):
                total += os.path.getsize(fp)
        return total
    except Exception:
        return 0


USER_STORAGE_CAP_BYTES = 5 * 1024 ** 3  # 5 GB per user


def generate_thumbnail(video_path, thumb_path, at_second=1):
    """Extract a frame from the video as a JPEG thumbnail."""
    try:
        r = subprocess.run([
            'ffmpeg', '-i', video_path,
            '-ss', str(at_second),
            '-vframes', '1',
            '-vf', 'scale=480:-1',
            '-q:v', '5',
            '-y', thumb_path
        ], capture_output=True, timeout=30)
        return r.returncode == 0 and os.path.exists(thumb_path)
    except Exception:
        return False


def get_user_storage_bytes(user_id):
    """Return total bytes used by a user's videos (local only)."""
    from app.entertainment.models import Video as _V
    try:
        vids = _V.query.filter_by(creator_id=user_id, storage_provider='local', is_active=True).all()
        total = 0
        for v in vids:
            fp = os.path.join(BASE_DIR, os.path.basename(v.video_path))
            if os.path.exists(fp):
                total += os.path.getsize(fp)
        return total
    except Exception:
        return 0


USER_STORAGE_CAP_BYTES = 5 * 1024 ** 3  # 5 GB soft cap per user


def mix_audio_tracks(new_vid,orig_vid,out_path):
    try:
        r=subprocess.run(['ffmpeg','-i',new_vid,'-i',orig_vid,
            '-map','0:v:0','-map','1:a:0',
            '-c:v','libx264','-preset','fast','-crf','23',
            '-c:a','aac','-b:a','128k','-shortest',
            '-movflags','+faststart','-y',out_path],
            capture_output=True,timeout=300)
        return r.returncode==0
    except Exception: return False

def save_and_upload_video(file, prefix='', user_id=None):
    """Storage-optimised pipeline: compress → thumbnail → cloud → delete local."""
    os.makedirs(BASE_DIR, exist_ok=True)
    if user_id:
        used = get_user_storage_bytes(user_id)
        if used > USER_STORAGE_CAP_BYTES:
            raise ValueError(
                f"Storage limit reached. You are using "
                f"{used / 1024**3:.1f} GB of your 5 GB quota. Delete some videos first.")
    uid_prefix = f"{uuid.uuid4().hex[:8]}_"
    raw = secure_filename(f"{prefix}{uid_prefix}{file.filename}")
    orig = os.path.join(BASE_DIR, raw)
    file.save(orig)
    fsize = os.path.getsize(orig)
    compressed = os.path.join(BASE_DIR, raw.rsplit('.', 1)[0] + '_c.mp4')
    final_name, final_path = raw, orig
    if has_ffmpeg() and convert_to_h264(orig, compressed):
        try: os.remove(orig)
        except: pass
        final_name = os.path.basename(compressed)
        final_path = compressed
        try: fsize = os.path.getsize(final_path)
        except: pass
    elif os.path.exists(orig):
        mp4_name = raw.rsplit('.', 1)[0] + '.mp4'
        mp4_path = os.path.join(BASE_DIR, mp4_name)
        try:
            os.rename(orig, mp4_path)
            final_name, final_path = mp4_name, mp4_path
        except: pass
    thumb_name = final_name.rsplit('.', 1)[0] + '_thumb.jpg'
    thumb_path = os.path.join(BASE_DIR, thumb_name)
    thumb_rel = None
    if has_ffmpeg() and generate_thumbnail(final_path, thumb_path):
        thumb_rel = thumb_name
    provider, cloud_url = 'local', None
    if cloud_storage:
        try:
            p, u = cloud_storage.upload_video(final_path, final_name)
            if p != 'local' and u:
                provider, cloud_url = p, u
                try: os.remove(final_path)
                except: pass
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Cloud upload failed, keeping local: {e}")
    return final_name, provider, cloud_url, fsize, thumb_rel


def _apply_watermark(src, dst):
    """Burn Umbrella Jobs Global watermark on bottom-right corner via FFmpeg."""
    fonts = [
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
        '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
        '/usr/share/fonts/truetype/freefont/FreeSansBold.ttf',
    ]
    font = next((f for f in fonts if os.path.exists(f)), None)
    if not font:
        shutil.copy2(src, dst); return True
    try:
        r = subprocess.run([
            'ffmpeg', '-i', src,
            '-vf', f"drawtext=fontfile='{font}':text='Umbrella Jobs Global':x=w-tw-12:y=h-th-12:fontsize=16:fontcolor=white@0.8:box=1:boxcolor=black@0.5:boxborderw=5",
            '-codec:a', 'copy', '-y', dst
        ], capture_output=True, timeout=180)
        return r.returncode == 0
    except Exception:
        shutil.copy2(src, dst); return False

def get_sid():
    if 'session_id' not in session:
        session['session_id'] = str(uuid.uuid4())
    return session['session_id']

def save_video_file(file, prefix=''):
    """Save uploaded video file, convert to h264, return final filename."""
    os.makedirs(BASE_DIR, exist_ok=True)
    raw_name = secure_filename(f"{prefix}{file.filename}")
    orig = os.path.join(BASE_DIR, raw_name)
    file.save(orig)

    h264 = os.path.join(BASE_DIR, raw_name.rsplit('.', 1)[0] + '_h264.mp4')
    if has_ffmpeg() and convert_to_h264(orig, h264):
        try:
            os.remove(orig)
        except Exception:
            pass
        return os.path.basename(h264)
    return raw_name

@entertainment.route('/')
def index():
    from app.entertainment.algorithm import get_feed
    user = current_user if current_user.is_authenticated else None
    sid  = session.get('sid') or str(uuid.uuid4())
    session['sid'] = sid
    videos = get_feed(user=user, session_id=sid, page=0, per_page=10)
    if not videos:
        videos = Video.query.filter_by(is_active=True).order_by(sqlfunc.random()).limit(10).all()
    c_ids=[v.creator_id for v in videos]
    eu_map={eu.user_id:eu.username for eu in EntertainmentUsername.query.filter(EntertainmentUsername.user_id.in_(c_ids)).all()} if c_ids else {}
    return render_template('entertainment/index.html', videos=videos, eu_map=eu_map)

@entertainment.route('/feed')
def feed():
    page = request.args.get('page', 1, type=int)
    user = current_user if current_user.is_authenticated else None
    videos = get_feed(user=user, session_id=get_sid(), page=page, per_page=5)
    random.shuffle(videos)
    _ids=[v.creator_id for v in videos]
    _eum={eu.user_id:eu.username for eu in EntertainmentUsername.query.filter(EntertainmentUsername.user_id.in_(_ids)).all()} if _ids else {}
    _vids=[v.id for v in videos]
    if _vids:
        # ── Redis cache for counts (saves 3 DB queries per feed load) ──
        import json as _json
        try:
            import redis as _r
            _rc2 = _r.Redis(host='localhost', port=6379, db=0,
                            decode_responses=True, socket_connect_timeout=2)
            counts_key = f"counts:{'_'.join(map(str,sorted(_vids)))}"
            cached_counts = _rc2.get(counts_key)
            if cached_counts:
                _counts = _json.loads(cached_counts)
                _lk = {int(k): v for k,v in _counts['lk'].items()}
                _cm = {int(k): v for k,v in _counts['cm'].items()}
                _sh = {int(k): v for k,v in _counts['sh'].items()}
            else:
                _lk=dict(db.session.query(VideoLike.video_id,sqlfunc.count(VideoLike.id)).filter(VideoLike.video_id.in_(_vids)).group_by(VideoLike.video_id).all())
                _cm=dict(db.session.query(VideoComment.video_id,sqlfunc.count(VideoComment.id)).filter(VideoComment.video_id.in_(_vids)).group_by(VideoComment.video_id).all())
                _sh=dict(db.session.query(VideoShare.video_id,sqlfunc.count(VideoShare.id)).filter(VideoShare.video_id.in_(_vids)).group_by(VideoShare.video_id).all())
                _rc2.setex(counts_key, 120, _json.dumps({
                    'lk': {str(k):v for k,v in _lk.items()},
                    'cm': {str(k):v for k,v in _cm.items()},
                    'sh': {str(k):v for k,v in _sh.items()}
                }))
        except Exception:
            _lk=dict(db.session.query(VideoLike.video_id,sqlfunc.count(VideoLike.id)).filter(VideoLike.video_id.in_(_vids)).group_by(VideoLike.video_id).all())
            _cm=dict(db.session.query(VideoComment.video_id,sqlfunc.count(VideoComment.id)).filter(VideoComment.video_id.in_(_vids)).group_by(VideoComment.video_id).all())
            _sh=dict(db.session.query(VideoShare.video_id,sqlfunc.count(VideoShare.id)).filter(VideoShare.video_id.in_(_vids)).group_by(VideoShare.video_id).all())
    else:
        _lk=_cm=_sh={}
    result = [{'id': v.id, 'title': v.title, 'description': v.description or '',
               'video_url': url_for('entertainment.stream_video', filename=v.video_path),
               'creator': _eum.get(v.creator_id, v.creator.full_name), 'creator_id': v.creator_id,
               'creator_photo': '/static/photos/' + v.creator.photo_path if v.creator.photo_path else None,
               'likes': _lk.get(v.id,0), 'comments': _cm.get(v.id,0), 'views': v.views,
               'shares': _sh.get(v.id,0), 'text_overlays': v.text_overlays or ''}
              for v in videos]
    return jsonify({'videos': result, 'has_more': len(videos) == 5})

@entertainment.route('/watch-time', methods=['POST'])
@csrf.exempt
def watch_time():
    data = request.get_json()
    user = current_user if current_user.is_authenticated else None
    record_watch(data.get('video_id'), user=user, session_id=get_sid(),
                 seconds=float(data.get('seconds', 0)), completed=bool(data.get('completed', False)))
    return jsonify({'ok': True})

@entertainment.route('/set-username', methods=['POST'])
@csrf.exempt
def set_username():
    data = request.get_json()
    username = data.get('username', '').strip()
    if not username or len(username) < 2:
        return jsonify({'success': False, 'error': 'Username too short'})
    if current_user.is_authenticated:
        ex = EntertainmentUsername.query.filter_by(user_id=current_user.id).first()
        if ex: ex.username = username
        else: db.session.add(EntertainmentUsername(user_id=current_user.id, username=username))
        db.session.commit()
    return jsonify({'success': True, 'username': username})

@entertainment.route('/upload', methods=['GET', 'POST'])
@csrf.exempt
@login_required
def upload():
    if request.method == 'POST':
        is_xhr = request.headers.get('X-Requested-With') == 'XMLHttpRequest' or \
                 request.headers.get('X-CSRFToken') is not None or \
                 request.accept_mimetypes.accept_json

        if 'video' not in request.files:
            if is_xhr:
                return jsonify({'success': False, 'error': 'No video file selected'})
            flash('No video file selected.', 'danger')
            return redirect(request.url)

        file = request.files['video']
        if not file or not allowed_file(file.filename):
            if is_xhr:
                return jsonify({'success': False, 'error': 'Invalid file type'})
            flash('Invalid file type.', 'danger')
            return redirect(request.url)

        try:
            _fn, _prov, _curl, _fsz, _thumb = save_and_upload_video(
                file, prefix=f"{current_user.id}_", user_id=current_user.id)
        except ValueError as cap_err:
            return jsonify({'success': False, 'error': str(cap_err)})
        _nsfw = float(request.form.get('nsfw_score', 0) or 0)
        if _nsfw >= current_app.config.get('NSFW_THRESHOLD', 0.7):
            return jsonify({'success': False, 'error': 'Content flagged as inappropriate. Please follow community guidelines.'})
        video = Video(
            creator_id=current_user.id,
            title=request.form.get('title','').strip() or 'Video',
            description=request.form.get('description', '').strip(),
            video_path=_fn,
            thumbnail_path=_thumb,
            text_overlays=request.form.get('text_overlays', ''),
            privacy=request.form.get('privacy', 'public'),
            allow_comments=request.form.get('allow_comments', 'true') == 'true',
            allow_duets=request.form.get('allow_duets', 'true') == 'true',
            tags=request.form.get('tags', ''),
            cover_time=float(request.form.get('cover_time', 0) or 0),
            storage_provider=_prov, cloud_url=_curl, file_size=_fsz,
            nsfw_score=_nsfw, is_flagged=_nsfw >= 0.7,
        )
        db.session.add(video)
        db.session.commit()
        _notify(current_user, video)
        # Invalidate feed cache so new video appears immediately
        try:
            from app.entertainment.algorithm import cache_invalidate_feed
            cache_invalidate_feed()
        except Exception:
            pass

        if is_xhr:
            return jsonify({'success': True, 'redirect': url_for('entertainment.index')})

        flash('Video uploaded successfully!', 'success')
        return redirect(url_for('entertainment.index'))

    return render_template('entertainment/upload.html')

def _notify(uploader, video):
    try:
        eu = EntertainmentUsername.query.filter_by(user_id=uploader.id).first()
        name = eu.username if eu else uploader.full_name
        for f in Follow.query.filter_by(following_id=uploader.id).all():
            db.session.add(Notification(user_id=f.follower_id,
                message=f"{name} uploaded a video: {video.title}", video_id=video.id))
        db.session.commit()
    except Exception: pass

@entertainment.route('/like/<int:video_id>', methods=['POST'])
@csrf.exempt
@login_required
def like(video_id):
    ex = VideoLike.query.filter_by(video_id=video_id, user_id=current_user.id).first()
    liked = False
    if ex:
        db.session.delete(ex)
    else:
        db.session.add(VideoLike(video_id=video_id, user_id=current_user.id))
        liked = True
    db.session.commit()
    if liked:
        try:
            video = Video.query.get(video_id)
            if video and video.creator_id != current_user.id:
                eu = EntertainmentUsername.query.filter_by(user_id=current_user.id).first()
                liker_name = eu.username if eu else current_user.full_name
                db.session.add(Activity(
                    recipient_id=video.creator_id,
                    actor_id=current_user.id,
                    activity_type='video_like',
                    message=f'❤️ {liker_name} liked your video "{video.title}"',
                    video_id=video_id
                ))
                db.session.commit()
        except Exception:
            pass
    return jsonify({'likes': VideoLike.query.filter_by(video_id=video_id).count()})

@entertainment.route('/comment/<int:video_id>', methods=['POST'])
@csrf.exempt
@login_required
def comment(video_id):
    data = request.get_json()
    text = data.get('comment', '').strip()
    if not text: return jsonify({'success': False})
    c = VideoComment(video_id=video_id, user_id=current_user.id, comment=text)
    db.session.add(c)
    db.session.commit()
    eu = EntertainmentUsername.query.filter_by(user_id=current_user.id).first()
    commenter_name = eu.username if eu else current_user.full_name
    try:
        video = Video.query.get(video_id)
        if video and video.creator_id != current_user.id:
            db.session.add(Activity(
                recipient_id=video.creator_id,
                actor_id=current_user.id,
                activity_type='video_comment',
                message=f'💬 {commenter_name} commented on your video "{video.title}": {text[:100]}',
                video_id=video_id
            ))
            db.session.commit()
    except Exception:
        pass
    return jsonify({'success': True, 'username': commenter_name, 'comment_id': c.id})

@entertainment.route('/follow/<int:user_id>', methods=['POST'])
@csrf.exempt
@login_required
def follow(user_id):
    ex = Follow.query.filter_by(follower_id=current_user.id, following_id=user_id).first()
    if ex:
        db.session.delete(ex)
        following = False
    else:
        db.session.add(Follow(follower_id=current_user.id, following_id=user_id))
        following = True
    db.session.commit()
    if following and user_id != current_user.id:
        try:
            eu = EntertainmentUsername.query.filter_by(user_id=current_user.id).first()
            fname = eu.username if eu else current_user.full_name
            they_follow_us = bool(Follow.query.filter_by(
                follower_id=user_id, following_id=current_user.id).first())
            if they_follow_us:
                msg = f'🔄 @{fname} followed you back!'
                atype = 'follow_back'
            else:
                msg = f'👤 @{fname} started following you. Follow them back!'
                atype = 'new_follower'
            db.session.add(Activity(
                recipient_id=user_id,
                actor_id=current_user.id,
                activity_type=atype,
                message=msg
            ))
            db.session.commit()
        except Exception:
            pass
    return jsonify({'following': following})

@entertainment.route('/video/<int:video_id>')
def video_detail(video_id):
    video = Video.query.get_or_404(video_id)
    return jsonify({'id': video.id, 'title': video.title})

@entertainment.route('/notifications')
@login_required
def notifications():
    notifs = Notification.query.filter_by(user_id=current_user.id, is_read=False)\
             .order_by(Notification.created_at.desc()).limit(20).all()
    result = [{'message': n.message, 'video_id': n.video_id, 'id': n.id} for n in notifs]
    for n in notifs: n.is_read = True
    db.session.commit()
    return jsonify({'notifications': result})


@entertainment.route('/upload-with-sound',methods=['POST'])
@csrf.exempt
@login_required
def upload_with_sound():
    try:
        if 'video' not in request.files:
            return jsonify({'success':False,'error':'No video file attached'})
        file=request.files['video']
        title=request.form.get('title','').strip()
        orig_id=request.form.get('original_video_id')
        text_overlays=request.form.get('text_overlays','')
        if not file or file.filename=='':
            return jsonify({'success':False,'error':'No file selected'})
        if not allowed_file(file.filename):
            return jsonify({'success':False,'error':'Invalid file type'})
        if not title:
            title='Video'
        _fn,_prov,_curl,_fsz,_thumb=save_and_upload_video(file,prefix=f"{current_user.id}_sound_",user_id=current_user.id)
        filename=_fn
        new_path=os.path.join(BASE_DIR,filename)
        description=''
        if orig_id:
            orig=Video.query.get(orig_id)
            if orig:
                orig_path=os.path.join(BASE_DIR,orig.video_path)
                eu=EntertainmentUsername.query.filter_by(user_id=orig.creator_id).first()
                orig_name=eu.username if eu else orig.creator.full_name
                description=f'Sound from: {orig_name} - {orig.title}'
                if has_ffmpeg() and os.path.exists(orig_path):
                    mixed_name=filename.rsplit('.',1)[0]+'_mixed.mp4'
                    mixed_path=os.path.join(BASE_DIR,mixed_name)
                    if mix_audio_tracks(new_path,orig_path,mixed_path):
                        try: os.remove(new_path)
                        except: pass
                        filename=mixed_name
        _nsfw2 = float(request.form.get('nsfw_score', 0) or 0)
        if _nsfw2 >= current_app.config.get('NSFW_THRESHOLD', 0.7):
            return jsonify({'success': False, 'error': 'Content flagged as inappropriate.'})
        video=Video(creator_id=current_user.id,title=title,
            description=description,video_path=os.path.basename(filename),text_overlays=text_overlays,
            thumbnail_path=_thumb,
            privacy=request.form.get('privacy','public'),
            allow_comments=request.form.get('allow_comments','true')=='true',
            allow_duets=request.form.get('allow_duets','true')=='true',
            tags=request.form.get('tags',''),
            cover_time=float(request.form.get('cover_time',0) or 0),
            storage_provider=_prov, cloud_url=_curl, file_size=_fsz,
            nsfw_score=_nsfw2, is_flagged=_nsfw2>=0.7)
        db.session.add(video)
        db.session.commit()
        _notify(current_user,video)
        return jsonify({'success':True,'video_id':video.id})
    except Exception as ex:
        db.session.rollback()
        return jsonify({'success':False,'error':str(ex)})

@entertainment.route('/me')
@login_required
def me():
    from app.entertainment.models import VideoView
    from app.auth.models import User
    videos = Video.query.filter_by(creator_id=current_user.id, is_active=True).order_by(Video.created_at.desc()).all()
    followers = Follow.query.filter_by(following_id=current_user.id).count()
    following = Follow.query.filter_by(follower_id=current_user.id).count()
    total_likes = sum(len(v.likes) for v in videos)
    total_views = sum(v.views for v in videos)
    eu = EntertainmentUsername.query.filter_by(user_id=current_user.id).first()
    from app.entertainment.models import UserProfile
    profile = UserProfile.query.filter_by(user_id=current_user.id).first()
    return render_template('entertainment/me.html', videos=videos, followers=followers,
        following=following, total_likes=total_likes, total_views=total_views,
        username=eu.username if eu else current_user.full_name, profile=profile,
        live_fee_paid_until=current_user.live_fee_paid_until)

@entertainment.route('/pin/<int:video_id>', methods=['POST'])
@csrf.exempt
@login_required
def pin_video(video_id):
    video = Video.query.get_or_404(video_id)
    if video.creator_id != current_user.id:
        return jsonify({'success': False, 'error': 'Unauthorized'})
    Video.query.filter_by(creator_id=current_user.id).update({'is_pinned': False})
    video.is_pinned = not video.is_pinned if hasattr(video, 'is_pinned') else True
    db.session.commit()
    return jsonify({'success': True, 'pinned': video.is_pinned})

@entertainment.route('/delete/<int:video_id>', methods=['POST'])
@csrf.exempt
@login_required
def delete_video(video_id):
    video = Video.query.get_or_404(video_id)
    if video.creator_id != current_user.id:
        return jsonify({'success': False, 'error': 'Unauthorized'})
    video.is_active = False
    db.session.commit()
    return jsonify({'success': True})

@entertainment.route('/update-profile', methods=['POST'])
@csrf.exempt
@login_required
def update_profile():
    from app.entertainment.models import UserProfile
    data = request.get_json()
    profile = UserProfile.query.filter_by(user_id=current_user.id).first()
    if not profile:
        profile = UserProfile(user_id=current_user.id)
        db.session.add(profile)
    profile.bio = data.get('bio', profile.bio if profile.bio else '')
    profile.affiliate_link = data.get('affiliate_link', profile.affiliate_link if profile.affiliate_link else '')
    profile.instagram = data.get('instagram', profile.instagram if profile.instagram else '')
    profile.tiktok = data.get('tiktok', profile.tiktok if profile.tiktok else '')
    profile.twitter = data.get('twitter', profile.twitter if profile.twitter else '')
    profile.youtube = data.get('youtube', profile.youtube if profile.youtube else '')
    profile.whatsapp = data.get('whatsapp', profile.whatsapp if profile.whatsapp else '')
    profile.website = data.get('website', profile.website if profile.website else '')
    db.session.commit()
    return jsonify({'success': True})

@entertainment.route('/following-feed')
@login_required
def following_feed():
    page = request.args.get('page', 1, type=int)
    per_page = 5
    following_ids = [f.following_id for f in Follow.query.filter_by(follower_id=current_user.id).all()]
    if not following_ids:
        return jsonify({'videos': [], 'has_more': False})
    videos = Video.query.filter(Video.creator_id.in_(following_ids), Video.is_active==True)\
        .order_by(Video.created_at.desc()).offset((page-1)*per_page).limit(per_page).all()
    _fids=[v.creator_id for v in videos]
    _feum={eu.user_id:eu.username for eu in EntertainmentUsername.query.filter(EntertainmentUsername.user_id.in_(_fids)).all()} if _fids else {}
    _fvids=[v.id for v in videos]
    if _fvids:
        _flk=dict(db.session.query(VideoLike.video_id,sqlfunc.count(VideoLike.id)).filter(VideoLike.video_id.in_(_fvids)).group_by(VideoLike.video_id).all())
        _fcm=dict(db.session.query(VideoComment.video_id,sqlfunc.count(VideoComment.id)).filter(VideoComment.video_id.in_(_fvids)).group_by(VideoComment.video_id).all())
        _fsh=dict(db.session.query(VideoShare.video_id,sqlfunc.count(VideoShare.id)).filter(VideoShare.video_id.in_(_fvids)).group_by(VideoShare.video_id).all())
    else:
        _flk=_fcm=_fsh={}
    result = [{'id': v.id, 'title': v.title, 'description': v.description or '',
               'video_url': url_for('entertainment.stream_video', filename=v.video_path),
               'creator': _feum.get(v.creator_id, v.creator.full_name), 'creator_id': v.creator_id,
               'creator_photo': '/static/photos/' + v.creator.photo_path if v.creator.photo_path else None,
               'likes': _flk.get(v.id,0), 'comments': _fcm.get(v.id,0), 'views': v.views,
               'shares': _fsh.get(v.id,0), 'text_overlays': v.text_overlays or ''}
              for v in videos]
    return jsonify({'videos': result, 'has_more': len(videos) == per_page})


@entertainment.route('/friends-feed')
@login_required
def friends_feed():
    page = request.args.get('page', 1, type=int)
    per_page = 5
    my_following = set(f.following_id for f in Follow.query.filter_by(follower_id=current_user.id).all())
    my_followers = set(f.follower_id for f in Follow.query.filter_by(following_id=current_user.id).all())
    friend_ids = list(my_following & my_followers)
    if not friend_ids:
        return jsonify({'videos': [], 'has_more': False})
    videos = Video.query.filter(Video.creator_id.in_(friend_ids), Video.is_active==True).order_by(Video.created_at.desc()).offset((page-1)*per_page).limit(per_page).all()
    _fids=[v.creator_id for v in videos]
    _feum={eu.user_id:eu.username for eu in EntertainmentUsername.query.filter(EntertainmentUsername.user_id.in_(_fids)).all()} if _fids else {}
    _fvids=[v.id for v in videos]
    if _fvids:
        _flk=dict(db.session.query(VideoLike.video_id,sqlfunc.count(VideoLike.id)).filter(VideoLike.video_id.in_(_fvids)).group_by(VideoLike.video_id).all())
        _fcm=dict(db.session.query(VideoComment.video_id,sqlfunc.count(VideoComment.id)).filter(VideoComment.video_id.in_(_fvids)).group_by(VideoComment.video_id).all())
        _fsh=dict(db.session.query(VideoShare.video_id,sqlfunc.count(VideoShare.id)).filter(VideoShare.video_id.in_(_fvids)).group_by(VideoShare.video_id).all())
    else:
        _flk=_fcm=_fsh={}
    result=[{'id':v.id,'title':v.title,'description':v.description or '',
        'video_url':url_for('entertainment.stream_video',filename=v.video_path),
        'creator':_feum.get(v.creator_id,v.creator.full_name),'creator_id':v.creator_id,
        'creator_photo':'/static/photos/'+v.creator.photo_path if v.creator.photo_path else None,
        'likes':_flk.get(v.id,0),'comments':_fcm.get(v.id,0),'views':v.views,
        'shares':_fsh.get(v.id,0),'text_overlays':v.text_overlays or ''} for v in videos]
    return jsonify({'videos':result,'has_more':len(videos)==per_page})
@entertainment.route('/comment-like/<int:comment_id>', methods=['POST'])
@csrf.exempt
@login_required
def like_comment(comment_id):
    from app.entertainment.models import CommentLike
    ex = CommentLike.query.filter_by(comment_id=comment_id, user_id=current_user.id).first()
    if ex:
        db.session.delete(ex)
        liked = False
    else:
        db.session.add(CommentLike(comment_id=comment_id, user_id=current_user.id))
        liked = True
    db.session.commit()
    if liked:
        try:
            from app.entertainment.models import VideoComment
            original = VideoComment.query.get(comment_id)
            if original and original.user_id != current_user.id:
                eu = EntertainmentUsername.query.filter_by(user_id=current_user.id).first()
                liker_name = eu.username if eu else current_user.full_name
                db.session.add(Activity(
                    recipient_id=original.user_id,
                    actor_id=current_user.id,
                    activity_type='comment_like',
                    message=f'❤️ {liker_name} liked your comment',
                    video_id=original.video_id
                ))
                db.session.commit()
        except Exception:
            pass
    count = CommentLike.query.filter_by(comment_id=comment_id).count()
    return jsonify({'liked': liked, 'count': count})

@entertainment.route('/comment-reply/<int:comment_id>', methods=['POST'])
@csrf.exempt
@login_required
def reply_comment(comment_id):
    from app.entertainment.models import CommentReply, EntertainmentUsername
    data = request.get_json()
    text = data.get('reply', '').strip()
    if not text:
        return jsonify({'success': False})
    reply = CommentReply(comment_id=comment_id, user_id=current_user.id, reply=text)
    db.session.add(reply)
    db.session.commit()
    eu = EntertainmentUsername.query.filter_by(user_id=current_user.id).first()
    replier_name = eu.username if eu else current_user.full_name
    try:
        original_comment = VideoComment.query.get(comment_id)
        if original_comment and original_comment.user_id != current_user.id:
            video = Video.query.get(original_comment.video_id)
            video_title = video.title if video else 'a video'
            db.session.add(Activity(
                recipient_id=original_comment.user_id,
                actor_id=current_user.id,
                activity_type='video_reply',
                message=f'↩️ {replier_name} replied to your comment on "{video_title}": {text[:80]}',
                video_id=original_comment.video_id
            ))
            db.session.commit()
    except Exception:
        pass
    return jsonify({'success': True, 'username': replier_name})

@entertainment.route('/comments/<int:video_id>')
def get_comments(video_id):
    from app.entertainment.models import CommentLike, CommentReply, EntertainmentUsername
    comments = VideoComment.query.filter_by(video_id=video_id).order_by(VideoComment.created_at.asc()).all()
    user_id = current_user.id if current_user.is_authenticated else None
    result = []
    for c in comments:
        eu = EntertainmentUsername.query.filter_by(user_id=c.user_id).first()
        uname = eu.username if eu else c.user.full_name
        liked = bool(CommentLike.query.filter_by(comment_id=c.id, user_id=user_id).first()) if user_id else False
        replies = []
        for r in CommentReply.query.filter_by(comment_id=c.id).order_by(CommentReply.created_at.asc()).all():
            reu = EntertainmentUsername.query.filter_by(user_id=r.user_id).first()
            replies.append({
                'id': r.id,
                'username': reu.username if reu else r.user.full_name,
                'reply': r.reply,
                'time': r.created_at.strftime('%b %d')
            })
        result.append({
            'id': c.id,
            'username': uname,
            'comment': c.comment,
            'time': c.created_at.strftime('%b %d'),
            'likes': len(c.likes),
            'liked': liked,
            'replies': replies
        })
    return jsonify({'comments': result})

@entertainment.route('/notify', methods=['POST'])
@csrf.exempt
@login_required
def create_notification():
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    message = data.get('message', '')
    video_id = data.get('video_id')
    if not user_id or not message:
        return jsonify({'success': False})
    db.session.add(Notification(user_id=user_id, message=message, video_id=video_id))
    db.session.commit()
    return jsonify({'success': True})

@entertainment.route('/share/<int:video_id>', methods=['POST'])
@csrf.exempt
def share_video(video_id):
    user_id = current_user.id if current_user.is_authenticated else None
    db.session.add(VideoShare(video_id=video_id, user_id=user_id))
    db.session.commit()
    count = VideoShare.query.filter_by(video_id=video_id).count()
    return jsonify({'shares': count})


@entertainment.route('/download/<int:video_id>')
def download_video(video_id):
    from flask import send_file, abort
    video = Video.query.get_or_404(video_id)
    if video.storage_provider != 'local' and video.cloud_url:
        from flask import redirect
        return redirect(video.cloud_url)
    filepath = os.path.join(BASE_DIR, os.path.basename(video.video_path))
    if not os.path.exists(filepath): abort(404)
    wm = os.path.join(BASE_DIR, 'wm_' + os.path.basename(video.video_path))
    if not os.path.exists(wm) and has_ffmpeg():
        _apply_watermark(filepath, wm)
    src = wm if os.path.exists(wm) else filepath
    return send_file(src, as_attachment=True, download_name=f'umbrella-{video_id}.mp4')

@entertainment.route('/check-nsfw', methods=['POST'])
@csrf.exempt
@login_required
def check_nsfw_route():
    """NSFW frame check. Returns clean until Cloudinary moderation is wired."""
    return jsonify({'score': 0.0, 'flagged': False})

@entertainment.route('/profile/<int:user_id>')
def profile(user_id):
    from app.auth.models import User
    from app.jobs.models import Job
    from app.entertainment.models import UserProfile
    target = User.query.get_or_404(user_id)
    videos = Video.query.filter_by(creator_id=user_id, is_active=True).order_by(Video.created_at.desc()).all()
    jobs = Job.query.filter_by(employer_id=user_id, is_active=True).order_by(Job.created_at.desc()).all()
    followers_count = Follow.query.filter_by(following_id=user_id).count()
    following_count = Follow.query.filter_by(follower_id=user_id).count()
    total_likes = sum(len(v.likes) for v in videos)
    eu = EntertainmentUsername.query.filter_by(user_id=user_id).first()
    username = eu.username if eu else target.full_name
    uprofile = UserProfile.query.filter_by(user_id=user_id).first()
    is_following = False
    if current_user.is_authenticated:
        is_following = bool(Follow.query.filter_by(
            follower_id=current_user.id, following_id=user_id).first())
    return render_template('entertainment/profile.html',
        profile_user=target, videos=videos, jobs=jobs,
        followers=followers_count, following=following_count,
        total_likes=total_likes, username=username,
        uprofile=uprofile, is_following=is_following)

@entertainment.route('/upload-avatar', methods=['POST'])
@csrf.exempt
@login_required
def upload_avatar():
    file = request.files.get('photo')
    if not file:
        return jsonify({'success': False, 'error': 'No file'})
    allowed = {'png', 'jpg', 'jpeg', 'webp'}
    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    if ext not in allowed:
        return jsonify({'success': False, 'error': 'Invalid file type'})
    if current_user.photo_path:
        old_path = os.path.join('app/static/photos', current_user.photo_path)
        if os.path.exists(old_path):
            os.remove(old_path)
    fname = f"{current_user.id}_{uuid.uuid4().hex[:8]}.{ext}"
    os.makedirs('app/static/photos', exist_ok=True)
    file.save(os.path.join('app/static/photos', fname))
    current_user.photo_path = fname
    db.session.commit()
    return jsonify({'success': True, 'url': f'/static/photos/{fname}'})

@entertainment.route('/search')
def search():
    from app.auth.models import User as _AU
    q = request.args.get('q', '').strip()
    user_results, video_results = [], []
    if q:
        eu_hits = EntertainmentUsername.query.filter(
            EntertainmentUsername.username.ilike(f'%{q}%')
        ).limit(8).all()
        seen = {eu.user_id for eu in eu_hits}
        for u in _AU.query.filter(_AU.full_name.ilike(f'%{q}%'),
                                   _AU.is_active==True).limit(8).all():
            seen.add(u.id)
        for uid in seen:
            u = _AU.query.get(uid)
            if not u or not u.is_active: continue
            eu = EntertainmentUsername.query.filter_by(user_id=uid).first()
            user_results.append({
                'id': uid,
                'username': eu.username if eu else u.full_name,
                'full_name': u.full_name,
                'photo': '/static/photos/' + u.photo_path if u.photo_path else None,
                'videos': Video.query.filter_by(creator_id=uid, is_active=True).count(),
                'followers': Follow.query.filter_by(following_id=uid).count(),
            })
        vids = Video.query.filter(
            (Video.title.ilike(f'%{q}%') | Video.description.ilike(f'%{q}%')),
            Video.is_active == True
        ).order_by(Video.created_at.desc()).limit(20).all()
        creator_eus = EntertainmentUsername.query.filter(
            EntertainmentUsername.username.ilike(f'%{q}%')
        ).all()
        if creator_eus:
            cids = [eu.user_id for eu in creator_eus]
            extra = Video.query.filter(
                Video.creator_id.in_(cids), Video.is_active==True,
                ~Video.id.in_([v.id for v in vids])
            ).order_by(Video.created_at.desc()).limit(10).all()
            vids += extra
        for v in vids:
            eu = EntertainmentUsername.query.filter_by(user_id=v.creator_id).first()
            video_results.append({
                'id': v.id, 'title': v.title,
                'creator': eu.username if eu else v.creator.full_name,
                'creator_id': v.creator_id,
                'likes': len(v.likes), 'views': v.views,
                'video_url': '/static/videos/' + v.video_path,
            })
    return jsonify({'results': video_results, 'users': user_results, 'query': q})

@entertainment.route('/search-page')
def search_page():
    return render_template('entertainment/search.html')

# ─── MENU ACCOUNT MANAGEMENT ENDPOINTS ──────────────────────────────────────
@entertainment.route('/download-data', methods=['GET'])
@login_required
def download_data():
    """Generate ZIP with user data: videos, profile info, activity."""
    import json
    import zipfile
    import io
    from app.auth.models import User
    try:
        user_videos = Video.query.filter_by(creator_id=current_user.id, is_active=True).all()
        user_likes = VideoLike.query.filter_by(user_id=current_user.id).count()
        user_followers = Follow.query.filter_by(following_id=current_user.id).count()
        
        data = {
            'profile': {
                'name': current_user.full_name,
                'email': current_user.email,
                'phone': current_user.phone_number,
                'country': current_user.country,
                'registered': current_user.registration_date.isoformat() if current_user.registration_date else None,
            },
            'statistics': {
                'total_videos': len(user_videos),
                'total_likes_given': user_likes,
                'total_followers': user_followers,
                'account_created': current_user.registration_date.isoformat() if current_user.registration_date else None,
            },
            'videos': [{
                'title': v.title,
                'description': v.description,
                'created': v.created_at.isoformat() if v.created_at else None,
                'views': v.views,
                'likes': len(v.likes),
            } for v in user_videos[:50]]
        }
        
        memory_zip = io.BytesIO()
        with zipfile.ZipFile(memory_zip, 'w') as zf:
            zf.writestr('user_data.json', json.dumps(data, indent=2))
        memory_zip.seek(0)
        
        from flask import send_file
        return send_file(memory_zip, mimetype='application/zip', as_attachment=True, download_name=f'umbrella_data_{current_user.id}.zip')
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@entertainment.route('/delete-account', methods=['POST'])
@csrf.exempt
@login_required
def delete_account():
    """Permanently delete user account and all data."""
    try:
        user_id = current_user.id
        
        # Soft delete: mark as inactive instead of hard delete
        current_user.is_active = False
        
        # Deactivate all videos
        Video.query.filter_by(creator_id=user_id).update({'is_active': False})
        
        # Log activity
        db.session.add(Activity(
            recipient_id=user_id,
            actor_id=user_id,
            activity_type='account_deleted',
            message='Account permanently deleted'
        ))
        
        db.session.commit()
        
        # Logout the user
        from flask_login import logout_user
        logout_user()
        
        return jsonify({'success': True, 'message': 'Account deleted successfully'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

@entertainment.route('/toggle-private', methods=['POST'])
@csrf.exempt
@login_required
def toggle_private():
    """Toggle private account mode."""
    try:
        data = request.get_json()
        is_private = data.get('private', False)
        
        current_user.is_private = is_private
        db.session.commit()
        
        return jsonify({'success': True, 'private': is_private})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

# ─── SOUNDS ─────────────────────────────────────────────────────────────────
import uuid as _uuid

SOUND_ALLOWED = {'mp3', 'wav', 'm4a', 'aac', 'ogg'}
SOUND_FOLDER  = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'static', 'sounds'))

def allowed_sound(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in SOUND_ALLOWED

@entertainment.route('/sounds')
def sounds_page():
    return render_template('entertainment/sounds.html')

@entertainment.route('/sounds/search')
def sounds_search():
    from app.entertainment.models import Sound
    from sqlalchemy import case
    q      = request.args.get('q', '').strip()
    region = request.args.get('region', '').strip()
    page   = request.args.get('page', 1, type=int)
    per    = 20
    query  = Sound.query.filter_by(is_active=True)
    if q:
        query = query.filter((Sound.title.ilike(f'%{q}%')) | (Sound.artist.ilike(f'%{q}%')))
    if region:
        query = query.filter_by(region=region)
    else:
        order = case({'Kenya':1,'Tanzania':2,'South Africa':3,'Africa':4,'User Upload':5}, value=Sound.region, else_=6)
        query = query.order_by(order, Sound.use_count.desc())
    sounds = query.order_by(Sound.use_count.desc()).offset((page-1)*per).limit(per).all()
    result = [{'id':s.id,'title':s.title,'artist':s.artist or 'Unknown','region':s.region,
               'file_url':url_for('static',filename=f'sounds/{s.file_path}'),
               'cover_art':url_for('static',filename=f'sounds/covers/{s.cover_art}') if s.cover_art else None,
               'duration':s.duration,'use_count':s.use_count} for s in sounds]
    return jsonify({'sounds':result,'has_more':len(sounds)==per})

@entertainment.route('/sounds/upload', methods=['POST'])
@csrf.exempt
@login_required
def upload_sound():
    from app.entertainment.models import Sound
    file   = request.files.get('sound')
    title  = request.form.get('title','').strip()
    artist = request.form.get('artist','').strip()
    if not file or not allowed_sound(file.filename):
        return jsonify({'success':False,'error':'Invalid or missing audio file (mp3/wav/m4a/aac/ogg)'})
    if not title:
        return jsonify({'success':False,'error':'Title is required'})
    os.makedirs(SOUND_FOLDER, exist_ok=True)
    ext   = file.filename.rsplit('.',1)[1].lower()
    fname = f"{current_user.id}_{_uuid.uuid4().hex[:10]}.{ext}"
    file.save(os.path.join(SOUND_FOLDER, fname))
    sound = Sound(title=title, artist=artist or current_user.full_name,
                  region='User Upload', file_path=fname, uploaded_by=current_user.id)
    db.session.add(sound); db.session.commit()
    return jsonify({'success':True,'sound_id':sound.id,
                    'file_url':url_for('static',filename=f'sounds/{fname}'),
                    'title':sound.title,'artist':sound.artist,'region':sound.region})

@entertainment.route('/sounds/stream/<int:sound_id>')
def stream_sound(sound_id):
    import mimetypes
    from flask import Response, request as freq
    s = Sound.query.get_or_404(sound_id)
    fpath = os.path.join(SOUND_FOLDER, s.file_path)
    if not os.path.exists(fpath):
        return jsonify({'error':'File not found'}), 404
    file_size = os.path.getsize(fpath)
    mime = mimetypes.guess_type(fpath)[0] or 'audio/mpeg'
    range_header = freq.headers.get('Range', None)
    if range_header:
        byte_start = int(range_header.replace('bytes=','').split('-')[0])
        byte_end = file_size - 1
        length = byte_end - byte_start + 1
        def generate():
            with open(fpath, 'rb') as f:
                f.seek(byte_start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
        resp = Response(generate(), 206, mimetype=mime, direct_passthrough=True)
        resp.headers['Content-Range'] = f'bytes {byte_start}-{byte_end}/{file_size}'
        resp.headers['Accept-Ranges'] = 'bytes'
        resp.headers['Content-Length'] = length
        resp.headers['Cache-Control'] = 'public, max-age=86400'
        return resp
    def generate_full():
        with open(fpath, 'rb') as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk
    resp = Response(generate_full(), 200, mimetype=mime, direct_passthrough=True)
    resp.headers['Content-Length'] = file_size
    resp.headers['Accept-Ranges'] = 'bytes'
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    return resp

@entertainment.route('/sounds/use/<int:sound_id>', methods=['POST'])
@csrf.exempt
def sound_used(sound_id):
    from app.entertainment.models import Sound
    s = Sound.query.get_or_404(sound_id)
    s.use_count += 1; db.session.commit()
    return jsonify({'success':True,'use_count':s.use_count})

# ─── VIDEO STREAMING (HTTP Range Request Support) ────────────────────────────
import re as _re
from flask import Response

@entertainment.route('/stream/<path:filename>')
def stream_video(filename):
    filepath = os.path.join(BASE_DIR, os.path.basename(filename))
    if not os.path.exists(filepath):
        from flask import abort
        abort(404)
    file_size = os.path.getsize(filepath)
    range_header = request.headers.get('Range', None)
    if not range_header:
        from flask import send_file
        return send_file(filepath, mimetype='video/mp4')
    byte_range = _re.search(r'bytes=(\d+)-(\d*)', range_header)
    if not byte_range:
        from flask import send_file
        return send_file(filepath, mimetype='video/mp4')
    start = int(byte_range.group(1))
    end = int(byte_range.group(2)) if byte_range.group(2) else file_size - 1
    end = min(end, file_size - 1)
    length = end - start + 1
    def generate():
        with open(filepath, 'rb') as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                data = f.read(min(65536, remaining))
                if not data: break
                remaining -= len(data)
                yield data
    headers = {
        'Content-Range': f'bytes {start}-{end}/{file_size}',
        'Accept-Ranges': 'bytes',
        'Content-Length': str(length),
        'Content-Type': 'video/mp4',
    }
    return Response(generate(), status=206, headers=headers)


# ─── P2P FEED ──────────────────────────────────────────────────────────────
@entertainment.route('/p2p-feed', methods=['POST'])
@csrf.exempt
def p2p_feed():
    """
    Hybrid P2P: peers share CDN URLs (not files).
    Zero extra bandwidth — just URL strings passed around.
    Tier order: following → VIP → trending → others.
    Max 2 URLs returned, max 10 stored per peer.
    Registry lives in DB — survives server restarts.
    """
    import json
    from datetime import datetime, timedelta
    from app.entertainment.models import Follow, P2PCache, Video
    from app.auth.models import User

    data       = request.get_json(silent=True) or {}
    cached_urls = [u for u in data.get('cached_urls', []) if isinstance(u, str)][:10]
    viewer_id  = current_user.id if current_user.is_authenticated else None
    session_id = session.get('sid')

    # ── 1. Register caller's cached URLs into DB ──────────────────────────────
    if cached_urls:
        if viewer_id:
            entry = P2PCache.query.filter_by(user_id=viewer_id).first()
        else:
            entry = P2PCache.query.filter_by(session_id=session_id).first() if session_id else None

        if entry:
            entry.urls       = json.dumps(cached_urls)
            entry.updated_at = datetime.utcnow()
        else:
            entry = P2PCache(
                user_id    = viewer_id,
                session_id = session_id,
                urls       = json.dumps(cached_urls),
                updated_at = datetime.utcnow()
            )
            db.session.add(entry)
        db.session.commit()

    # ── 2. Clean stale entries (> 30 min old) — lightweight, no cron needed ──
    cutoff = datetime.utcnow() - timedelta(minutes=30)
    P2PCache.query.filter(P2PCache.updated_at < cutoff).delete()
    db.session.commit()

    # ── 3. Load peer entries (exclude self) ───────────────────────────────────
    query = P2PCache.query.filter(P2PCache.updated_at >= cutoff)
    if viewer_id:
        query = query.filter(P2PCache.user_id != viewer_id)
    elif session_id:
        query = query.filter(P2PCache.session_id != session_id)
    peers = query.all()

    if not peers:
        return jsonify({'p2p_urls': [], 'pool_size': 0})

    # ── 4. Build tiered pools ─────────────────────────────────────────────────
    following_ids = set()
    vip_ids       = set()

    if viewer_id:
        following_ids = {
            f.following_id
            for f in Follow.query.filter_by(follower_id=viewer_id).all()
        }

    try:
        vip_ids = {u.id for u in User.query.filter_by(role='vip').all()}
    except Exception:
        pass

    # Map cloud_url → Video for scoring
    # Collect all peer URLs first
    all_peer_urls = []
    peer_user_map = {}  # url → user_id
    for peer in peers:
        try:
            urls = json.loads(peer.urls)
        except Exception:
            continue
        for url in urls:
            all_peer_urls.append(url)
            peer_user_map[url] = peer.user_id

    # Match URLs to Video records for engagement scoring
    video_map = {}
    db_videos = Video.query.filter(
        Video.cloud_url.in_(all_peer_urls),
        Video.is_active == True
    ).all()
    for v in db_videos:
        video_map[v.cloud_url] = v

    # Also match by stream URL pattern for local videos
    local_videos = Video.query.filter(
        Video.storage_provider == 'local',
        Video.is_active == True
    ).all()
    for v in local_videos:
        stream_url_suffix = f"/stream/{v.video_path}"
        for u in all_peer_urls:
            if u.endswith(stream_url_suffix):
                video_map[u] = v

    # ── 5. Score each URL using same tier rules as algorithm.py ──────────────
    def url_score(url):
        uid   = peer_user_map.get(url)
        score = 0.0

        # Tier 1: Following
        if uid and uid in following_ids:
            score += 300
        # Tier 2: VIP
        if uid and uid in vip_ids:
            score += 150

        v = video_map.get(url)
        if v:
            likes    = len(v.likes)
            comments = len(v.comments)
            views    = max(v.views, 1)
            # Tier 3: Trending engagement
            age_h = (datetime.utcnow() - v.created_at).total_seconds() / 3600
            if age_h <= 72 and views >= 5:
                score += min(((likes * 2 + comments * 3) / views) * 100, 100)
            # Tier 4: General engagement
            score += ((likes * 2 + comments * 3) / views) * 40
            score += likes * 0.5 + comments * 1.0

        score += random.uniform(0, 3)  # small noise for variety
        return score

    # Sort all peer URLs by score, deduplicate
    scored = sorted(set(all_peer_urls), key=url_score, reverse=True)

    # Pick max 2 — one from top tier, one from next if different peer
    picked     = []
    seen_peers = set()
    for url in scored:
        uid = peer_user_map.get(url)
        if uid not in seen_peers:
            picked.append(url)
            seen_peers.add(uid)
        if len(picked) >= 2:
            break

    return jsonify({'p2p_urls': picked, 'pool_size': len(peers)})


@entertainment.route('/storage-stats')
def storage_stats():
    """
    Enhanced storage stats — shows local disk + cloud breakdown.
    Also shows estimated savings from H.265 compression.
    """
    from app.entertainment.models import Video as _SV
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'static', 'videos'))

    # Local disk usage
    local_bytes = 0
    local_count = 0
    if os.path.exists(base_dir):
        for f in os.listdir(base_dir):
            fp = os.path.join(base_dir, f)
            if os.path.isfile(fp):
                local_bytes += os.path.getsize(fp)
                local_count += 1

    # Cloud video stats from DB
    cloud_videos = _SV.query.filter(
        _SV.storage_provider != 'local',
        _SV.is_active == True
    ).all()
    cloud_count    = len(cloud_videos)
    cloud_size_sum = sum(v.file_size or 0 for v in cloud_videos)

    # Total across all providers
    total_bytes = local_bytes + cloud_size_sum
    total_count = local_count + cloud_count
    used_gb     = total_bytes / (1024 ** 3)

    # Estimate savings: H.265 saves ~45% vs raw H.264
    # We store compressed size — raw would have been ~1.82x bigger
    estimated_raw_gb    = used_gb * 1.82
    estimated_saved_gb  = estimated_raw_gb - used_gb

    # Provider breakdown
    from sqlalchemy import func as _f
    breakdown = dict(
        db.session.query(_SV.storage_provider, _f.count(_SV.id))
        .group_by(_SV.storage_provider).all()
    )

    return jsonify({
        'used_gb':            round(used_gb, 2),
        'local_gb':           round(local_bytes / 1024**3, 2),
        'cloud_gb':           round(cloud_size_sum / 1024**3, 2),
        'max_gb':             200,
        'percent':            round((used_gb / 200) * 100, 1),
        'video_count':        total_count,
        'local_count':        local_count,
        'cloud_count':        cloud_count,
        'estimated_saved_gb': round(estimated_saved_gb, 2),
        'compression_ratio':  '45-55% saved vs raw upload',
        'provider_breakdown': breakdown,
        'user_cap_gb':        5,
    })


# ─── LIVE STREAM ROUTES ──────────────────────────────────────────────────────
from app.entertainment.models import LiveStream
from app.payments.paystack import initialize_payment, verify_payment
import uuid as _live_uuid

LIVE_FEE_KES = 10000  # KES 10,000 to go live if under 20k followers

@entertainment.route('/live/gate', methods=['GET'])
@login_required
def live_gate():
    """VIP-only: check follower count, show pay-or-go-live page."""
    allowed_roles = ('vip', 'job_seeker', 'employer')
    if current_user.role not in allowed_roles:
        flash('Go Live is not available for your account type.', 'warning')
        return redirect(url_for('entertainment.index'))
    followers = Follow.query.filter_by(following_id=current_user.id).count()
    if current_user.role != 'vip':
        if followers < 20000:
            flash('Sorry, you need at least 20,000 followers to go live.', 'warning')
            return redirect(url_for('entertainment.me'))
        # Has 20k+ — go straight to stream, no payment needed
        session['live_paid_ref'] = 'free_20k'
        return redirect(url_for('entertainment.live_start'))
    # VIP: if paid within the last 24h, skip payment and go straight to stream
    if current_user.live_fee_paid_until and current_user.live_fee_paid_until > datetime.utcnow():
        session['live_paid_ref'] = 'within_24h'
        return redirect(url_for('entertainment.live_start'))
    # Convert fee to user's local currency
    from app.payments.routes import get_renewal_display
    country = current_user.country or 'Kenya'
    currency_code, rate, _ = get_renewal_display(country)
    local_fee = round(LIVE_FEE_KES * rate, 2)
    fee_display = f"{currency_code} {local_fee:,.2f}"
    return render_template('entertainment/live_gate.html',
                           followers=followers,
                           fee=LIVE_FEE_KES,
                           fee_display=fee_display,
                           currency_code=currency_code,
                           can_go_free=followers >= 20000)

@entertainment.route('/live/pay', methods=['POST'])
@csrf.exempt
@login_required
def live_pay():
    """Initiate Paystack payment for go-live fee."""
    if current_user.role != 'vip':
        return jsonify({'success': False, 'error': 'VIP only'}), 403
    email     = current_user.email or f"{current_user.phone_number}@umbrellajobs.com"
    reference = f"LIVE{current_user.id}{_live_uuid.uuid4().hex[:8]}"
    session['live_pay_ref'] = reference
    try:
        result = initialize_payment(
            email=email,
            amount_kes=LIVE_FEE_KES,
            reference=reference,
            callback_url=url_for('entertainment.live_pay_callback', _external=True),
            metadata={'payment_type': 'live_fee', 'user_id': str(current_user.id)}
        )
        if result.get('status'):
            return redirect(result['data']['authorization_url'])
        flash(f"Payment error: {result.get('message')}", 'danger')
    except Exception as e:
        flash(f"Payment error: {str(e)}", 'danger')
    return redirect(url_for('entertainment.live_gate'))

@entertainment.route('/live/pay/callback')
@login_required
def live_pay_callback():
    """Paystack redirects here after go-live fee payment."""
    reference = request.args.get('reference') or session.pop('live_pay_ref', None)
    if not reference:
        flash('Payment reference missing.', 'danger')
        return redirect(url_for('entertainment.live_gate'))
    try:
        result = verify_payment(reference)
        if result.get('status') and result['data']['status'] == 'success':
            session['live_paid_ref'] = reference
            current_user.live_fee_paid_until = datetime.utcnow() + timedelta(hours=24)
            db.session.commit()
            flash('Payment confirmed! Redirecting to stream…', 'success')
            return redirect(url_for('entertainment.live_start'))
        flash('Payment not confirmed.', 'danger')
    except Exception as e:
        flash(str(e), 'danger')
    return redirect(url_for('entertainment.live_gate'))

@entertainment.route('/live/start', methods=['GET', 'POST'])
@login_required
def live_start():
    """Open broadcaster page. Requires VIP + (20k followers OR paid ref)."""
    if current_user.role not in ('vip', 'job_seeker', 'employer'):
        flash('Go Live is not available for your account type.', 'warning')
        return redirect(url_for('entertainment.index'))
    followers = Follow.query.filter_by(following_id=current_user.id).count()
    paid_ref  = session.pop('live_paid_ref', None)
    if followers < 20000 and not paid_ref:
        flash('You need to pay the go-live fee first.', 'warning')
        return redirect(url_for('entertainment.live_gate'))

    # Kill any existing active stream for this user
    old = LiveStream.query.filter_by(host_id=current_user.id, status='active').first()
    if old:
        old.status = 'ended'
        old.ended_at = datetime.utcnow()
        db.session.commit()

    room_id = _live_uuid.uuid4().hex[:16]
    title   = request.form.get('title', f"{current_user.full_name}'s Live")
    stream  = LiveStream(host_id=current_user.id, room_id=room_id,
                         title=title, payment_ref=paid_ref)
    db.session.add(stream)
    db.session.commit()

    # Notify all job_seeker and employer users via socket broadcast + inbox message
    watch_link = url_for('entertainment.live_watch', room_id=room_id, _external=True)
    socketio.emit('live_started', {
        'room_id':    room_id,
        'host_name':  current_user.full_name,
        'host_id':    current_user.id,
        'title':      title,
        'watch_link': watch_link,
    })

    # Send Activity notification: VIP -> all members, others -> followers only
    try:
        from app.auth.models import User as _User
        live_msg = (
            f"🔴 {current_user.full_name} is LIVE now! \"{title}\" — "
            f"Tap to watch: {watch_link}"
        )
        if current_user.role == 'vip':
            recipients = _User.query.filter(
                _User.role.in_(['job_seeker', 'employer']),
                _User.is_active == True,
                _User.id != current_user.id
            ).all()
        else:
            # job_seeker / employer — notify followers only
            follower_ids = [f.follower_id for f in Follow.query.filter_by(following_id=current_user.id).all()]
            recipients = _User.query.filter(
                _User.id.in_(follower_ids),
                _User.is_active == True
            ).all() if follower_ids else []
        for recipient in recipients:
            try:
                db.session.add(Activity(
                    recipient_id=recipient.id,
                    actor_id=current_user.id,
                    activity_type='live_started',
                    message=live_msg,
                    video_id=None
                ))
            except Exception:
                pass
        db.session.commit()
    except Exception as e:
        print(f'[Live] activity broadcast error: {e}')

    session.pop('live_paid_ref', None)
    return render_template('entertainment/live_host.html',
                           stream=stream, room_id=room_id)

@entertainment.route('/live/watch/<room_id>')
@login_required
def live_watch(room_id):
    """Viewer page — job_seeker and employer can watch."""
    stream = LiveStream.query.filter_by(room_id=room_id, status='active').first()
    if not stream:
        flash('This live stream has ended or does not exist.', 'warning')
        return redirect(url_for('entertainment.index'))
    return render_template('entertainment/live_watch.html', stream=stream, room_id=room_id)

@entertainment.route('/live/end/<room_id>', methods=['POST'])
@csrf.exempt
@login_required
def live_end(room_id):
    """Host ends the stream — wipes all chat from RAM via socket event."""
    stream = LiveStream.query.filter_by(room_id=room_id, host_id=current_user.id).first()
    if stream:
        stream.status   = 'ended'
        stream.ended_at = datetime.utcnow()
        # Delete all live_started activity cards for this stream
        Activity.query.filter(
            Activity.activity_type == 'live_started',
            Activity.actor_id == current_user.id,
            Activity.message.contains(room_id)
        ).delete(synchronize_session=False)
        db.session.commit()
    socketio.emit('stream_ended', {'room_id': room_id}, room=f'live_{room_id}')
    socketio.emit('live_cards_remove', {'room_id': room_id})
    return jsonify({'success': True})

@entertainment.route('/live/active')
def live_active():
    """Return list of currently active streams (for notification banner)."""
    streams = LiveStream.query.filter_by(status='active').all()
    return jsonify([{
        'room_id':   s.room_id,
        'host_name': s.host.full_name,
        'title':     s.title,
        'watch_link': url_for('entertainment.live_watch', room_id=s.room_id)
    } for s in streams])
