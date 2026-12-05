class Video {
    constructor(url, backUrl) {
        this.url = url;
        this.backUrl = backUrl;
        this.video = document.getElementById('video');
        this.error = document.getElementById('error');
    }
    addListeners() {
        // When autoplay is blocked (e.g. iOS Low Power Mode) Safari shows its
        // own play button; tapping it must start the stream, not go back.
        // Check the state on press: by the time the click reaches us, Safari's
        // button has already called play().
        let pausedOnPress = false;
        this.video.addEventListener('pointerdown', () => {
            pausedOnPress = this.video.paused;
        });
        this.video.addEventListener('click', () => {
            if (pausedOnPress) {
                this.video.play().catch((error) => console.log("play error", error));
                return;
            }
            window.location = this.backUrl;
        });
    }
    loadSource() {
        // Where hls.js would fall back to ManagedMediaSource (iOS/iPadOS), the
        // system pauses buffering at will and live streams stall, so let
        // Apple's native player handle HLS instead.
        const preferNative = window.ManagedMediaSource && this.video.canPlayType('application/vnd.apple.mpegurl');
        if (!preferNative && Hls.isSupported()) {
            var hls = new Hls();
            hls.loadSource(this.url);
            hls.attachMedia(this.video);
            hls.on(Hls.Events.ERROR, (event, data) => {
                console.log("error", event, data);
                if (!this.error.textContent) {
                    this.error.style.display = 'block';
                    this.error.textContent += data.details + " ";
                }
            });
        }
        else if (this.video.canPlayType('application/vnd.apple.mpegurl')) {
            this.video.src = this.url;
            this.video.addEventListener('error', (event) => {
                console.log("error", event, this.video.error);
                if (!this.error.textContent) {
                    this.error.style.display = 'block';
                    this.error.textContent += (this.video.error?.message || "Playback error") + " ";
                }
            });
        }
        else {
            console.warn('Your browser does not support MSE');
        }
    }
    play() {
        this.addListeners();
        this.loadSource();
    }
}

// Chromecast support (Chrome only; the launcher stays hidden elsewhere and
// when no cast devices are on the network). The receiver plays the stream on
// its own, so `url` must be absolute and reachable without our session.
// Failures happen here and on the receiver, out of our server's sight, so
// they're posted to `reporting.url` too.
function setupCast(url, title, subtitle, reporting) {
    const reportError = (stage, error) => {
        console.log("cast error", stage, error);
        const el = document.getElementById('error');
        el.style.display = 'block';
        el.textContent = "Cast failed: " + error;
        fetch(reporting.url, {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': reporting.csrfToken},
            body: JSON.stringify({cam: reporting.cam, stage: stage, error: String(error)}),
        }).catch(() => {});
    };
    window.__onGCastApiAvailable = (isAvailable) => {
        if (!isAvailable) {
            return;
        }
        const context = cast.framework.CastContext.getInstance();
        context.setOptions({
            receiverApplicationId: chrome.cast.media.DEFAULT_MEDIA_RECEIVER_APP_ID,
            autoJoinPolicy: chrome.cast.AutoJoinPolicy.ORIGIN_SCOPED,
        });
        const loadCam = () => {
            const session = context.getCurrentSession();
            if (!session) {
                return;
            }
            // A resumed session follows the cam page you're on, unless the
            // receiver is already showing this cam.
            const current = session.getMediaSession();
            if (current?.media?.metadata?.title === title) {
                return;
            }
            const media = new chrome.cast.media.MediaInfo(url, 'application/x-mpegurl');
            media.streamType = chrome.cast.media.StreamType.LIVE;
            media.hlsSegmentFormat = chrome.cast.media.HlsSegmentFormat.TS;
            media.metadata = new chrome.cast.media.GenericMediaMetadata();
            media.metadata.title = title;
            media.metadata.subtitle = subtitle;
            const request = new chrome.cast.media.LoadRequest(media);
            request.autoplay = true;
            // The callback API, unlike CastSession.loadMedia's promise, passes
            // on the receiver's description and detailed error code, which
            // tell a stream it can't decode from one it can't fetch.
            const describe = (error) => [error.code, error.description, error.details && JSON.stringify(error.details)]
                .filter(Boolean).join(' ');
            session.getSessionObj().loadMedia(request, (mediaSession) => {
                // The receiver can accept the load and fail later: it then
                // goes idle with an error.
                let reported = false;
                mediaSession.addUpdateListener(() => {
                    if (!reported && mediaSession.idleReason === chrome.cast.media.IdleReason.ERROR) {
                        reported = true;
                        reportError('playback', 'receiver playback error');
                    }
                });
            }, (error) => reportError('load', describe(error)));
        };
        context.addEventListener(
            cast.framework.CastContextEventType.SESSION_STATE_CHANGED,
            (event) => {
                if (event.sessionState === cast.framework.SessionState.SESSION_STARTED ||
                    event.sessionState === cast.framework.SessionState.SESSION_RESUMED) {
                    loadCam();
                } else if (event.sessionState === cast.framework.SessionState.SESSION_START_FAILED) {
                    reportError('session', event.errorCode);
                }
            },
        );
        loadCam();
    };
}
