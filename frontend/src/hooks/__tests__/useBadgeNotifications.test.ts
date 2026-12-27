import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "../../test-utils/renderHook";
import { useBadgeNotifications } from "../useBadgeNotifications";
import type { NotificationUpdate } from "../useNotificationWebSocket";

const socket = vi.hoisted(() => ({
  receive: undefined as ((update: unknown) => void) | undefined,
}));

vi.mock("../useNotificationWebSocket", () => ({
  useNotificationWebSocket: (options: {
    onNotificationCreated: (update: unknown) => void;
  }) => {
    socket.receive = options.onNotificationCreated;
    return { connectionState: "connected" };
  },
}));

const award: NotificationUpdate = {
  id: "7",
  notificationType: "BADGE",
  createdAt: "2026-01-01T00:00:00Z",
  isRead: false,
  data: { badge_id: 3, badge_name: "Closer" },
  actor: { id: "1", slug: "clever-fox" },
};

describe("useBadgeNotifications", () => {
  afterEach(cleanup);

  it("names whoever gave the badge by their public handle", () => {
    const { result } = renderHook(() => useBadgeNotifications());
    act(() => socket.receive?.(award));
    expect(result.current.newBadges).toHaveLength(1);
    expect(result.current.newBadges[0]).toMatchObject({
      badgeName: "Closer",
      awardedBy: { id: "1", username: "clever-fox" },
    });
  });

  it("has nobody to name for an automatic badge", () => {
    const { result } = renderHook(() => useBadgeNotifications());
    act(() => socket.receive?.({ ...award, actor: undefined }));
    expect(result.current.newBadges[0].awardedBy).toBeUndefined();
  });
});
