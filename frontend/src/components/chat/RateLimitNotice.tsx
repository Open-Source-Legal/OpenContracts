import React from "react";
import { Clock } from "lucide-react";
import styled from "styled-components";
import { OS_LEGAL_COLORS } from "../../assets/configurations/osLegalStyles";
import type { RateLimitNoticeText } from "../../hooks/useRateLimitNotice";

const Notice = styled.div`
  display: flex;
  flex-shrink: 0;
  align-items: center;
  gap: 0.625rem;
  padding: 0.75rem 1rem;
  margin: 0.5rem 1rem;
  border-radius: 12px;
  background: ${OS_LEGAL_COLORS.surfaceHover};
  color: ${OS_LEGAL_COLORS.textPrimary};
  font-size: 0.875rem;
  line-height: 1.4;

  &[data-empty="true"] {
    padding: 0;
    margin: 0;
  }

  svg {
    flex-shrink: 0;
    color: ${OS_LEGAL_COLORS.textSecondary};
  }
`;

/**
 * Shown above the chat input while the server does not accept messages.
 *
 * Screen readers announce a status region that was there before its text, and
 * again after each change. So it is always rendered, without the countdown.
 */
export const RateLimitNotice: React.FC<{
  notice: RateLimitNoticeText | null;
}> = ({ notice }) => (
  <Notice data-testid="rate-limit-notice" data-empty={!notice}>
    {notice && <Clock size={16} aria-hidden />}
    <span>
      <span role="status">{notice?.message}</span>
      {notice?.retry && ` ${notice.retry}`}
    </span>
  </Notice>
);
