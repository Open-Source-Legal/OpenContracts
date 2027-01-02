import React, { useEffect, useState } from "react";
import styled from "styled-components";
import {
  JSON_EDITOR_ROWS,
  JSON_INDENT_SPACES,
} from "../../../assets/configurations/constants";
import { OS_LEGAL_COLORS } from "../../../assets/configurations/osLegalStyles";
import { parseJsonContainer } from "../../../utils/json";

interface JsonEditorProps {
  value: object;
  /** Receives the parsed JSON, or undefined while the text is invalid. */
  onChange: (value: object | undefined) => void;
}

/** Text editor for a JSON object or array, with inline validation. */
export const JsonEditor: React.FC<JsonEditorProps> = ({ value, onChange }) => {
  const source = JSON.stringify(value, null, JSON_INDENT_SPACES);
  const [text, setText] = useState(source);

  // Compare serialized content, so a re-render with an equal value keeps typing.
  useEffect(() => {
    setText(source);
  }, [source]);

  const { error } = parseJsonContainer(text);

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
