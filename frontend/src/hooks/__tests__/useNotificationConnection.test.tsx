/** One notification socket per tab, however many hooks listen. */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MockedProvider } from "@apollo/client/testing";
import { MemoryRouter } from "react-router-dom";
import { act, cleanup, renderHook } from "../../test-utils/renderHook";
import { authToken } from "../../graphql/cache";
import { useBadgeNotifications } from "../useBadgeNotifications";
import { useExtractCompletionNotification } from "../useExtractCompletionNotification";
import { useJobNotifications } from "../useJobNotifications";
import { useNotificationWebSocket } from "../useNotificationWebSocket";

class FakeSocket {
  static OPEN = 1;
  static CLOSED = 3;
  static all: FakeSocket[] = [];
  static get open() {
    return FakeSocket.all.filter((s) => s.readyState !== FakeSocket.CLOSED);
  }

  readyState = 0;
  sent: string[] = [];
  onopen?: () => void;
  onclose?: (event: { code: number }) => void;
  onmessage?: (event: { data: string }) => void;

  constructor(readonly url: string) {
    FakeSocket.all.push(this);
  }
  send(data: string) {
    this.sent.push(data);
  }
  close(code = 1000) {
    this.readyState = FakeSocket.CLOSED;
    this.onclose?.({ code });
  }
  serve(...messages: object[]) {
    act(() =>
      messages.forEach((data) =>
        this.onmessage?.({ data: JSON.stringify(data) })
      )
    );
  }
  accept(sessionId: string) {
    act(() => {
      this.readyState = FakeSocket.OPEN;
      this.onopen?.();
    });
    this.serve(
      { type: "AUTH_OK", user_id: 1, anonymous: false },
      { type: "CONNECTED", session_id: sessionId }
    );
  }
}

const notification = (id: string, notificationType: string, data = {}) => ({
  type: "NOTIFICATION_CREATED",
  notificationId: id,
  notificationType,
  data,
});

const listen = (onNotificationCreated = vi.fn()) => ({
  ...renderHook(() => useNotificationWebSocket({ onNotificationCreated })),
  onNotificationCreated,
});

beforeEach(() => {
  FakeSocket.all = [];
  vi.stubGlobal("WebSocket", FakeSocket);
  authToken("token");
});

afterEach(() => {
  cleanup();
  authToken("");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("useNotificationConnection", () => {
  it("serves the app and an open extract page from one socket", () => {
    const onComplete = vi.fn();
    const extractId = window.btoa("ExtractType:7");
    const { result } = renderHook(
      () => ({
        badges: useBadgeNotifications(),
        jobs: useJobNotifications({ showToast: false }),
        extract: useExtractCompletionNotification({ extractId, onComplete }),
      }),
      {
        wrapper: ({ children }) => (
          <MockedProvider>
            <MemoryRouter>{children}</MemoryRouter>
          </MockedProvider>
        ),
      }
    );
    expect(FakeSocket.all).toHaveLength(1);

    const [socket] = FakeSocket.all;
    socket.accept("s-1");
    socket.serve(
      notification("1", "BADGE", { badge_id: 3, badge_name: "Reviewer" }),
      notification("2", "EXTRACT_COMPLETE", { extract_id: 7 })
    );

    const { badges, jobs, extract } = result.current;
    expect(badges.newBadges).toHaveLength(1);
    expect(jobs.recentJobs.map((job) => job.id)).toEqual(["2"]);
    expect(onComplete).toHaveBeenCalledTimes(1);
    for (const { connectionState } of [badges, jobs, extract]) {
      expect(connectionState).toBe("connected");
    }
  });

  it("gives a later listener the state of the open socket", () => {
    listen();
    FakeSocket.all[0].accept("s-1");

    const later = listen();

    expect(FakeSocket.all).toHaveLength(1);
    expect(later.result.current.connectionState).toBe("connected");
    expect(later.result.current.sessionId).toBe("s-1");
    act(() => later.result.current.sendPing());
    expect(FakeSocket.all[0].sent).toEqual(['{"type":"ping"}']);
  });

  it("keeps the socket when another listener leaves", () => {
    const owner = listen();
    const other = listen();
    FakeSocket.all[0].accept("s-1");

    other.unmount();
    FakeSocket.all[0].serve(notification("1", "MENTION"));

    expect(FakeSocket.all).toHaveLength(1);
    expect(owner.onNotificationCreated).toHaveBeenCalledTimes(1);
    expect(other.onNotificationCreated).not.toHaveBeenCalled();
  });

  it("hands over to the next listener when the owner leaves", () => {
    const owner = listen();
    const next = listen();
    FakeSocket.all[0].accept("s-1");

    owner.unmount();
    expect(FakeSocket.open).toHaveLength(1);
    expect(next.result.current.connectionState).toBe("disconnected");
    expect(next.result.current.sessionId).toBeNull();

    FakeSocket.open[0].accept("s-2");
    FakeSocket.open[0].serve(notification("1", "MENTION"));
    expect(next.result.current.sessionId).toBe("s-2");
    expect(next.onNotificationCreated).toHaveBeenCalledTimes(1);

    next.unmount();
    expect(FakeSocket.open).toHaveLength(0);
  });

  it("reopens one socket after a lost connection", () => {
    vi.useFakeTimers();
    try {
      const hooks = [listen(), listen(), listen()];
      FakeSocket.all[0].accept("s-1");
      act(() => FakeSocket.all[0].close(1006));
      act(() => {
        vi.advanceTimersByTime(3000);
      });
      expect(FakeSocket.all).toHaveLength(2);

      FakeSocket.all[1].accept("s-2");
      act(() => {
        vi.advanceTimersByTime(30000);
      });
      expect(FakeSocket.all[1].sent).toHaveLength(1);
      for (const { result } of hooks) {
        expect(result.current.sessionId).toBe("s-2");
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it("tries again for a page opened after the server refused the socket", () => {
    listen();
    FakeSocket.all[0].accept("s-1");
    act(() => FakeSocket.all[0].close(4003));
    expect(FakeSocket.open).toHaveLength(0);

    const page = listen();
    expect(FakeSocket.open).toHaveLength(1);
    listen(); // still connecting: no further attempt
    expect(FakeSocket.all).toHaveLength(2);

    FakeSocket.all[1].accept("s-2");
    FakeSocket.all[1].serve(notification("5", "EXTRACT_COMPLETE"));
    expect(page.onNotificationCreated).toHaveBeenCalledTimes(1);
  });

  it("does not let one failing listener keep a message from the others", () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => {});
    listen(
      vi.fn(() => {
        throw new Error("broken toast");
      })
    );
    const other = listen();
    FakeSocket.all[0].accept("s-1");
    FakeSocket.all[0].serve(notification("1", "MENTION"));

    expect(other.onNotificationCreated).toHaveBeenCalledTimes(1);
    expect(logged).toHaveBeenCalled();
  });
});
