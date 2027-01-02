# Frontend Requirements for Metadata Fields

This document outlines the frontend components and features needed to support the unified metadata system built on the Column/Datacell architecture.

## Architecture Overview

OpenContracts uses a **unified data model** where the same components handle both extracted data and manual metadata:

- **Fieldsets**: A corpus gets one fieldset for all its columns, with its first metadata column
- **Columns**: Define metadata schema with `is_manual_entry=true` for manual metadata
- **Datacells**: Store values with `extract=null` for manual metadata vs `extract=<Extract>` for extracted data
- **Validation**: The server checks the values that people enter. What an extract finds has the type of its column already

This eliminates duplication and provides consistent data handling throughout the application.

## Core Components Needed

### 1. Metadata Column Management UI

#### Corpus Settings Panel
- **Location**: Corpus settings/configuration page
- **Features**:
  - List all metadata columns for the corpus (where `is_manual_entry=true`)
  - Add new metadata column button
  - Edit/delete existing metadata columns
  - Reorder columns using `display_order` field
  - Show column usage statistics across corpus documents

#### Metadata Column Editor Modal/Form
- **Components**:
  - Column name input (`name` field)
  - Data type selector (`data_type` field from `METADATA_DATA_TYPES`)
  - Dynamic validation configuration panel (`validation_config` JSON)
  - Default value editor (`default_value` JSON)
  - Help text input (`help_text` field)
  - Display order input (`display_order` field)
  - Preview of how the column will render
  - Save/Cancel buttons

#### Data Type Specific Configuration Components
- **String/Text**: `min_length`, `max_length`, `regex_pattern` in `validation_config`
- **Numeric**: `min_value`, `max_value` in `validation_config`
- **Choice**: `choices` array in `validation_config` (required for CHOICE/MULTI_CHOICE)
- **Date/DateTime**: `min_date`, `max_date` in `validation_config`. Only the browser checks these, the server does not
- **Boolean**: `default_value` toggle

### 2. Document Metadata Entry UI

#### Metadata Panel in Document View
- **Location**: Side panel in document viewer
- **Features**:
  - Collapsible metadata section
  - Form with all corpus metadata columns (ordered by `display_order`)
  - Dynamic field rendering based on `data_type`
  - Real-time validation using column `validation_config`
  - Auto-save creating/updating Datacells
  - Show help text from column `help_text` field

#### Field Input Components by Data Type
- **STRING**: Text input with length validation
- **TEXT**: Textarea with length validation
- **BOOLEAN**: Toggle switch reflecting boolean validation
- **INTEGER**: Number input with range validation
- **FLOAT**: Number input with decimal and range validation
- **DATE**: Date picker with format and range validation
- **DATETIME**: DateTime picker with ISO 8601 format validation
- **URL**: Text input with URL format validation
- **EMAIL**: Text input with email format validation
- **CHOICE**: Dropdown using `validation_config.choices`
- **MULTI_CHOICE**: Multi-select using `validation_config.choices`
- **JSON**: JSON editor with syntax validation

### 3. Metadata Display Components

#### Document Card Metadata Display
- Show key metadata datacell values on document cards
- Configurable which columns to display
- Color coding based on datacell values (e.g., status)

#### Metadata Quick View
- Hover tooltip showing all metadata datacells
- Click to expand full metadata panel

### 4. Metadata Search and Filter

#### Advanced Search Panel
- Filter documents by metadata datacell values
- Support for:
  - Exact match (string, choice)
  - Range queries (numeric, date)
  - Boolean filters
  - Multi-value filters (multi-choice)
  - Null/not-null filters (where datacell exists/doesn't exist)

#### Filter Builder UI
- Visual query builder for complex metadata filters
- Save/load filter presets
- Export filtered results

### 5. Bulk Metadata Operations

#### Bulk Edit Modal
- Select multiple documents
- Update metadata datacells in bulk
- Options:
  - Set same value for all (creates/updates datacells)
  - Clear values (deletes datacells)
  - Find and replace in existing datacells

#### Import/Export
- CSV import/export for metadata datacells
- Column mapping UI for imports
- Validation preview using column validation rules

## GraphQL API Integration

`frontend/src/graphql/metadataOperations.ts` has the queries and mutations, and
[Metadata API Examples](./metadata_api_examples.md) explains them. `frontend/src/types/metadata.ts`
has the types, and `validateMetadataValue` next to them, which checks a value before it is sent.

`data` of a datacell is an object with the value in it, as in `{"value": "Draft"}`.

## What Exists

| Part | Where |
|------|-------|
| Column settings of a corpus | `frontend/src/components/corpuses/CorpusMetadataSettings.tsx` |
| Column editor | `frontend/src/components/widgets/modals/MetadataColumnModal.tsx` |
| Grid with the values of all documents | `frontend/src/components/documents/DocumentMetadataGrid.tsx` |
| Input for each data type | `frontend/src/components/metadata/editors/MetadataCellEditor.tsx` |
| Component tests | `frontend/tests/CorpusMetadataSettings.ct.tsx`, `frontend/tests/DocumentMetadataGrid.ct.tsx` and the `Metadata…` files next to them |

## User Experience Considerations

### 1. Progressive Disclosure
- Show required columns first (where `validationConfig.required=true`)
- Group columns by category if needed
- Collapsible sections for large schemas

### 2. Inline Validation
- Real-time validation matching backend `Datacell.clean()` logic
- Clear error messages using column `help_text`
- Visual indicators for validation state

### 3. Smart Defaults
- Pre-fill with column `default_value` when creating new datacells
- Remember user preferences per column type

### 4. Auto-save Strategy
- Save a moment after the last change, and not with every key. `DocumentMetadataGrid.tsx` does this
  in `debouncedSave`

### 5. Responsive Design
- Mobile-friendly column management
- Touch-optimized datacell entry
- Adaptive layouts for different screen sizes

## Performance Considerations

### Query Optimization
- Load the columns once for a corpus (`GET_CORPUS_METADATA_COLUMNS`)
- Load the values of all documents in view with one request (`GET_DOCUMENTS_METADATA_BATCH`), and
  not with one for each document

### Caching Strategy
- Cache column schemas at corpus level
- Cache datacells at document level
- Invalidate cache on schema changes

### Batch Operations
- One request can set several values, with an alias for each. See the
  [examples](./metadata_api_examples.md#2-setting-metadata-values-for-a-document)

## Testing Requirements

### Unit Tests
- Column configuration components
- Datacell input components for each data type
- Validation logic matching backend
- State management reducers

### Integration Tests
- Full metadata workflow (create column → enter datacell → save)
- GraphQL mutation/query integration
- Apollo Client cache behavior
- Bulk operations

### E2E Tests
- Complete corpus setup with metadata columns
- Document metadata entry flow
- Search and filter by metadata datacells
- Bulk edit operations across multiple documents

## Accessibility Requirements

- ARIA labels for all form inputs
- Keyboard navigation through metadata forms
- Screen reader support for validation errors
- High contrast mode compatibility
- Focus management in modals and panels

## Migration Considerations

### From Legacy Annotation System
1. **Data Migration**: Transform existing metadata annotations to datacells
2. **Schema Migration**: Convert annotation labels to columns
3. **UI Updates**: Replace annotation-based forms with column-based forms
4. **API Updates**: Update all GraphQL queries/mutations to new endpoints

### Component Migration Path
1. **Phase 1**: Read-only metadata display using new API
2. **Phase 2**: Individual datacell editing
3. **Phase 3**: Column schema management
4. **Phase 4**: Advanced search and filtering
5. **Phase 5**: Bulk operations and import/export

## Error Handling

### Validation Errors
- A refused value is no GraphQL error. `setMetadataValue` answers with `ok: false` and says why in
  `message`, so check `ok` after each request

### Network Errors
- Retry failed mutations automatically
- Show offline indicators
- Queue changes for when connectivity returns
- Optimistic updates with rollback on failure

## Security Considerations

### Input Sanitization
- Sanitize all user inputs before sending to backend
- Use parameterized GraphQL queries
- Validate JSON inputs for JSON data type columns

### Permission Handling
- Check corpus permissions before showing metadata UI
- Disable editing for read-only users
- Handle permission errors gracefully
