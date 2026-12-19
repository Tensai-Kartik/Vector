import { MissionEvent } from '../types';
import { getWebSocketUrl } from '../config';

const MAX_RECONNECT_ATTEMPTS = 5;
const BASE_RECONNECT_DELAY_MS = 500;
const MAX_RECONNECT_DELAY_MS = 5000;

export class MissionSocketClient {
  private eventWs: WebSocket | null = null;
  private streamWs: WebSocket | null = null;
  private eventReconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private streamReconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private eventSessionToken = 0;
  private streamSessionToken = 0;

  connectEvents(
    missionId: string,
    onEvent: (event: MissionEvent) => void,
    onError?: () => void
  ) {
    this.eventSessionToken += 1;
    const token = this.eventSessionToken;
    this.clearEventReconnectTimer();
    if (this.eventWs) {
      this.closeSocket(this.eventWs);
      this.eventWs = null;
    }
    this.openEventSocket(missionId, token, 0, onEvent, onError);
  }

  private openEventSocket(
    missionId: string,
    token: number,
    attempt: number,
    onEvent: (event: MissionEvent) => void,
    onError?: () => void
  ) {
    if (token !== this.eventSessionToken) return;
    const url = getWebSocketUrl(`/ws/missions/${missionId}`);
    try {
      const ws = new WebSocket(url);
      this.eventWs = ws;

      ws.onopen = () => {
        if (token !== this.eventSessionToken) {
          this.closeSocket(ws);
          return;
        }
        attempt = 0;
      };

      ws.onmessage = (msg) => {
        if (token !== this.eventSessionToken) return;
        try {
          const data = JSON.parse(msg.data) as MissionEvent;
          onEvent(data);
        } catch (err) {
          console.error('Failed to parse websocket event', err);
        }
      };

      ws.onerror = () => {
        if (token !== this.eventSessionToken) return;
        if (onError) onError();
      };

      ws.onclose = (closeEvent) => {
        if (token !== this.eventSessionToken) return;
        if (this.eventWs === ws) {
          this.eventWs = null;
        }
        if ((!closeEvent.wasClean || closeEvent.code !== 1000) && attempt < MAX_RECONNECT_ATTEMPTS) {
          const delay = Math.min(BASE_RECONNECT_DELAY_MS * Math.pow(2, attempt), MAX_RECONNECT_DELAY_MS);
          this.clearEventReconnectTimer();
          this.eventReconnectTimer = setTimeout(() => {
            this.openEventSocket(missionId, token, attempt + 1, onEvent, onError);
          }, delay);
        }
      };
    } catch {
      // Graceful fallback
    }
  }

  connectStream(
    missionId: string,
    onFrame: (base64Image: string) => void
  ) {
    this.streamSessionToken += 1;
    const token = this.streamSessionToken;
    this.clearStreamReconnectTimer();
    if (this.streamWs) {
      this.closeSocket(this.streamWs);
      this.streamWs = null;
    }
    this.openStreamSocket(missionId, token, 0, onFrame);
  }

  private openStreamSocket(
    missionId: string,
    token: number,
    attempt: number,
    onFrame: (base64Image: string) => void
  ) {
    if (token !== this.streamSessionToken) return;
    const url = getWebSocketUrl(`/ws/stream/${missionId}`);
    try {
      const ws = new WebSocket(url);
      this.streamWs = ws;

      ws.onopen = () => {
        if (token !== this.streamSessionToken) {
          this.closeSocket(ws);
          return;
        }
        attempt = 0;
      };

      ws.onmessage = (msg) => {
        if (token !== this.streamSessionToken) return;
        try {
          const payload = JSON.parse(msg.data) as { type?: string; data?: string };
          if (payload.type === 'screencast_frame' && payload.data) {
            onFrame(payload.data);
          }
        } catch (err) {
          console.error('Failed to parse screencast frame', err);
        }
      };

      ws.onerror = () => {
        // Suppress unhandled stream socket errors on quick disconnects
      };

      ws.onclose = (closeEvent) => {
        if (token !== this.streamSessionToken) return;
        if (this.streamWs === ws) {
          this.streamWs = null;
        }
        if ((!closeEvent.wasClean || closeEvent.code !== 1000) && attempt < MAX_RECONNECT_ATTEMPTS) {
          const delay = Math.min(BASE_RECONNECT_DELAY_MS * Math.pow(2, attempt), MAX_RECONNECT_DELAY_MS);
          this.clearStreamReconnectTimer();
          this.streamReconnectTimer = setTimeout(() => {
            this.openStreamSocket(missionId, token, attempt + 1, onFrame);
          }, delay);
        }
      };
    } catch {
      // Graceful fallback
    }
  }

  private clearEventReconnectTimer() {
    if (this.eventReconnectTimer) {
      clearTimeout(this.eventReconnectTimer);
      this.eventReconnectTimer = null;
    }
  }

  private clearStreamReconnectTimer() {
    if (this.streamReconnectTimer) {
      clearTimeout(this.streamReconnectTimer);
      this.streamReconnectTimer = null;
    }
  }

  private closeSocket(ws: WebSocket) {
    try {
      ws.onerror = null;
      ws.onclose = null;
      ws.onmessage = null;
      if (ws.readyState === WebSocket.OPEN) {
        ws.close(1000, 'Normal Closure');
      } else if (ws.readyState === WebSocket.CONNECTING) {
        ws.onopen = () => {
          try {
            ws.close(1000, 'Normal Closure');
          } catch (_) {}
        };
      }
    } catch (_) {}
  }

  disconnectAll() {
    this.eventSessionToken += 1;
    this.streamSessionToken += 1;
    this.clearEventReconnectTimer();
    this.clearStreamReconnectTimer();
    if (this.eventWs) {
      this.closeSocket(this.eventWs);
      this.eventWs = null;
    }
    if (this.streamWs) {
      this.closeSocket(this.streamWs);
      this.streamWs = null;
    }
  }
}
