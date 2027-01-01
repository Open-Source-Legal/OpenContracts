/**
 * ReopenApprovalButton
 *
 * Small button displayed in the chat header when the approval modal has been
 * dismissed but a tool call is still awaiting a decision (`ApprovalDialog`).
 */

import React from "react";
import { Button } from "@os-legal/ui";
import { OS_LEGAL_COLORS } from "../../assets/configurations/osLegalStyles";
import type { PendingApproval } from "./types";

export interface ReopenApprovalButtonProps {
  pendingApproval: PendingApproval | null;
  showApprovalModal: boolean;
  setShowApprovalModal: React.Dispatch<React.SetStateAction<boolean>>;
}

export const ReopenApprovalButton: React.FC<ReopenApprovalButtonProps> = ({
  pendingApproval,
  showApprovalModal,
  setShowApprovalModal,
}) => {
  if (!pendingApproval || showApprovalModal) return null;

  return (
    <Button
      size="sm"
      variant="secondary"
      onClick={() => setShowApprovalModal(true)}
      style={{
        background: OS_LEGAL_COLORS.folderIcon,
        color: "white",
        marginLeft: "1rem",
      }}
    >
      Pending Approval
    </Button>
  );
};
