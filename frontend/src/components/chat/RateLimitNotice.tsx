import React from "react";
import { Clock } from "lucide-react";
import styled from "styled-components";
import { OS_LEGAL_COLORS } from "../../assets/configurations/osLegalStyles";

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

  svg {
    flex-shrink: 0;
    color: ${OS_LEGAL_COLORS.textSecondary};
  }
`;

/** Shown above the chat input while the server does not accept messages. */
export const RateLimitNotice: React.FC<{ message: string | null }> = ({
  message,
}) =>
  message ? (
    <Notice role="status" data-testid="rate-limit-notice">
      <Clock size={16} aria-hidden />
      <span>{message}</span>
    </Notice>
  ) : null;
