"""Interruptible playback of this view's live Auto-speak sections."""

from collections import deque

from operating_system import audio


def ignored(_):
    pass


class AutoSpeak:
    def __init__(self, app):
        self.app = app
        self.session = self.reply = self.player = None
        self.queue = deque()
        self.finished = False
        self.through = 0
        self.turn = 0
        self.playing = False

    @property
    def progress(self):
        if self.reply is not None:
            return ("Speaking" if self.playing else "Synthesizing") + " · Ctrl+C to stop"
        return ""

    def clear(self):
        if self.player:
            self.player.stop()
        self.session = self.reply = self.player = None
        self.queue.clear()
        self.finished = self.playing = False

    def cancel(self, session, reply):
        self.app.request(lambda: self.app.connection.stop_auto_speak(session, reply),
                         failed=ignored, lane="urgent")

    def interrupt(self):
        self.through = max(self.through, self.turn)
        if self.reply and not self.finished:
            self.cancel(self.session, self.reply)
        self.clear()

    def event(self, event):
        reply = event["reply_entry_id"]
        phase = event["phase"]
        if phase == "preparing":
            sid = self.app.client.session
            self.turn = event["turn_seq"]
            if (self.turn <= self.through or self.app.dictation_state
                    or self.app.session_value("auto_speak") == "off"):
                self.cancel(sid, reply)
                return
            self.clear()
            self.session, self.reply = sid, reply
            self.player = audio.Playback()
        elif reply == self.reply:
            if phase == "audio":
                self.queue.append(event)
            elif phase == "finished":
                self.finished = True
            else:
                self.clear()
                if error := event.get("error"):
                    self.app.notify(error, severity="warning")
            self.advance()
        self.app.draw()

    def advance(self):
        if self.playing:
            return
        if not self.queue:
            if self.finished:
                self.clear()
            return
        part = self.queue.popleft()
        attachment = part["attachment_id"]
        suffix = ".wav" if "wav" in part["media_type"] else ".mp3"
        session, player = self.session, self.player
        self.playing = True

        def work():
            raw = self.app.connection.read_attachment(attachment, session=session)
            return audio.play_audio_bytes(raw, suffix=suffix, run=player.run)

        def done(played):
            if self.player is not player:
                return
            self.playing = False
            if not played:
                self.interrupt()
                self.app.notify("Couldn’t play this answer. Check your audio player.", severity="warning")
            else:
                self.advance()
            self.app.draw()

        self.app.request(work, then=done, failed=lambda error: done(None), lane="upload")
