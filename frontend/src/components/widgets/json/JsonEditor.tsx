import React, { useEffect, useState } from "react";
import styled from "styled-components";
import {
  JSON_EDITOR_ROWS,
  JSON_INDENT_SPACES,
} from "../../../assets/configurations/constants";
import { OS_LEGAL_COLORS } from "../../../assets/configurations/osLegalStyles";
import { parseJsonContainer } from "../../../utils/json";

interface JsonEditorProps {
  /** Read once, on mount, so a later change cannot replace what is being typed. */
  initialValue: object;
  /** Receives the parsed JSON, or undefined while the text is invalid. */
  onChange: (value: object | undefined) => void;
}

/** Text editor for a JSON object or array, with inline validation. */
export const JsonEditor: React.FC<JsonEditorProps> = ({
  initialValue,
  onChange,
}) => {
  const [text, setText] = useState(() =>
    JSON.stringify(initialValue, null, JSON_INDENT_SPACES)
  );
  const { error } = parseJsonContainer(text);

  // Report the shown text on mount, so what Save sends is what is on screen.
  useEffect(() => {
    onChange(parseJsonContainer(text).value);
  }, []);

  return (
    <div>
      <TextArea
        aria-label="JSON value"
        aria-invalid={Boolean(error)}
        rows={JSON_EDITOR_ROWS}
        spellCheck={false}
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          onChange(parseJsonContainer(e.target.value).value);
        }}
      />
      {error && <ErrorText role="alert">{error}</ErrorText>}
    </div>
  );
};

const TextArea = styled.textarea`
  box-sizing: border-box;
  width: 100%;
  padding: 12px;
  font-family: Menlo, Consolas, "DejaVu Sans Mono", monospace;
  font-size: 0.85rem;
  color: #111827;
  background: ${OS_LEGAL_COLORS.surfaceHover};
  border: 1px solid ${OS_LEGAL_COLORS.border};
  border-radius: 8px;
  resize: vertical;
`;

const ErrorText = styled.div`
  margin-top: 8px;
  font-size: 0.8rem;
  color: ${OS_LEGAL_COLORS.textSecondary};
`;
