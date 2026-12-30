- **`LITE_MAP_TILES=false` keeps a lite or desktop install from contacting
  OpenStreetMap.** A corpus's map opens zoomed to the places in its documents, so
  fetching its background tells OpenStreetMap that area. With the setting off, the
  frontend asks for no tiles (`REACT_APP_MAP_TILES`, read by
  `frontend/src/components/maps/AnnotationMap.tsx`), the policy in
  `config/settings/lite.py` blocks them, and the places are shown on an empty
  background. The default is on, and the standard stack is unchanged.
