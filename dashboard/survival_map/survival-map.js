/*
 * In-browser survival map (deck.gl over a MapLibre base map).
 *
 * The browser keeps the whole France grid in memory (about 1.2 million cells, a few MB),
 * so hovering, zooming and picking a tile never wait for Python. Python is only called
 * when a tile is clicked, to fill the detail card under the map.
 *
 * Works on its own page (window.SurvivalMap.create) and inside Streamlit (streamlit-bridge.js).
 */
(function () {
  "use strict";

  // GHSL grid (Mollweide, ESRI:54009): tile_id = grid_row * 1,000,000 + grid_col
  const EARTH_RADIUS_M = 6378137;
  const GRID_X0 = -18041000;
  const GRID_Y0 = 9000000;
  const CELL_M = 1000;
  const NO_TILE = 65535;
  const DEG = Math.PI / 180;

  // Below this zoom the France-wide image is enough; above it, exact 1 km squares are drawn
  const TILE_ZOOM = 8.5;
  const MAX_DRAWN_TILES = 160000;
  const FRANCE_BOUNDS = [[-5.3, 41.3], [9.7, 51.15]];
  const BASE_STYLE = "https://basemaps.cartocdn.com/gl/positron-gl-style/style.json";
  const OFFLINE_STYLE = {
    version: 8,
    sources: {},
    layers: [{ id: "background", type: "background", paint: { "background-color": "#e9edf0" } }],
  };

  // Same colours as app.py: slate for 0, red to green for positive scores
  const PALETTE = [[64, 82, 102], [215, 48, 39], [252, 141, 89], [254, 224, 139], [145, 207, 96], [26, 152, 80]];

  function scoreColor(score, limit) {
    if (!(score > 0)) return PALETTE[0];
    const intensity = 0.2 + 0.8 * Math.min(1, Math.max(0, score / Math.max(limit, 1e-6)));
    const scale = intensity * (PALETTE.length - 1);
    const lower = Math.floor(scale);
    const upper = Math.min(lower + 1, PALETTE.length - 1);
    const f = scale - lower;
    return PALETTE[lower].map((v, i) => Math.round(v * (1 - f) + PALETTE[upper][i] * f));
  }

  // ---------------------------------------------------------------------------
  // Projections (same formulas as app.py and PROJ)
  // ---------------------------------------------------------------------------
  function mollweideForward(lon, lat) {
    const lam = lon * DEG;
    const phi = lat * DEG;
    const target = Math.PI * Math.sin(phi);
    let theta = phi;
    for (let i = 0; i < 12; i++) {
      theta -= (2 * theta + Math.sin(2 * theta) - target) / (2 + 2 * Math.cos(2 * theta));
    }
    return [
      ((2 * Math.SQRT2) / Math.PI) * EARTH_RADIUS_M * lam * Math.cos(theta),
      Math.SQRT2 * EARTH_RADIUS_M * Math.sin(theta),
    ];
  }

  function mollweideInverse(x, y) {
    const theta = Math.asin(y / (Math.SQRT2 * EARTH_RADIUS_M));
    const phi = Math.asin((2 * theta + Math.sin(2 * theta)) / Math.PI);
    const lam = (Math.PI * x) / (2 * Math.SQRT2 * EARTH_RADIUS_M * Math.cos(theta));
    return [lam / DEG, phi / DEG];
  }

  function cellOf(lon, lat) {
    const [x, y] = mollweideForward(lon, lat);
    return [Math.floor((GRID_Y0 - y) / CELL_M), Math.floor((x - GRID_X0) / CELL_M)];
  }

  function cellCorners(row, col) {
    const x = GRID_X0 + col * CELL_M;
    const y = GRID_Y0 - row * CELL_M;
    return [
      mollweideInverse(x, y),
      mollweideInverse(x + CELL_M, y),
      mollweideInverse(x + CELL_M, y - CELL_M),
      mollweideInverse(x, y - CELL_M),
      mollweideInverse(x, y),
    ];
  }

  // ---------------------------------------------------------------------------
  // Data: one zlib-compressed file written by app.py (browser_map_data)
  //   uint32 header length | header JSON | padding to 2 bytes | planes of rows x cols cells:
  //   score x 10 (uint16, 65535 = no tile) | commune index (uint16) | population (uint16) |
  //   water % (uint8) | food % (uint8)
  // ---------------------------------------------------------------------------
  // Download with progress (bytes received), then inflate and split into typed arrays
  async function load(url, onProgress = () => {}) {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
    const total = Number(response.headers.get("Content-Length")) || 0;
    const reader = response.body.getReader();
    const chunks = [];
    let received = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
      received += value.length;
      const mb = (received / 1e6).toFixed(1);
      onProgress(total ? `Loading 1 km tiles… ${mb} / ${(total / 1e6).toFixed(1)} MB` : `Loading 1 km tiles… ${mb} MB`);
    }
    onProgress("Unpacking 1 km tiles…");
    return decode(new Blob(chunks));
  }

  async function decode(blob) {
    const stream = blob.stream().pipeThrough(new DecompressionStream("deflate"));
    const buffer = await new Response(stream).arrayBuffer();
    const headerLength = new DataView(buffer).getUint32(0, true);
    const header = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, 4, headerLength)));
    const n = header.rows * header.cols;
    let offset = 4 + headerLength;
    offset += offset % 2;
    const take = (Type) => {
      const array = new Type(buffer, offset, n);
      offset += n * Type.BYTES_PER_ELEMENT;
      return array;
    };
    return Object.assign(header, {
      score: take(Uint16Array),
      commune: take(Uint16Array),
      population: take(Uint16Array),
      water: take(Uint8Array),
      food: take(Uint8Array),
    });
  }

  function tileInfo(data, row, col) {
    const r = row - data.row0;
    const c = col - data.col0;
    if (r < 0 || c < 0 || r >= data.rows || c >= data.cols) return null;
    const i = r * data.cols + c;
    if (data.score[i] === NO_TILE) return null;
    const commune = data.commune[i];
    const pop = data.population[i];
    return {
      row,
      col,
      tile_id: row * 1000000 + col,
      score: data.score[i] / 10,
      commune: commune === NO_TILE ? "Unknown commune" : data.names[commune],
      departement: commune === NO_TILE ? "" : data.deps[commune],
      population: pop,
      populationCapped: pop === NO_TILE,
      water: data.water[i],
      food: data.food[i],
    };
  }

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }

  // ---------------------------------------------------------------------------
  // Map
  // ---------------------------------------------------------------------------
  async function loadStyle(url) {
    if (!url) return OFFLINE_STYLE;
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 5000);
      const response = await fetch(url, { signal: controller.signal });
      clearTimeout(timer);
      if (!response.ok) throw new Error(response.statusText);
      return await response.json();
    } catch (error) {
      console.warn("Base map unavailable, drawing without it:", error);
      return OFFLINE_STYLE;
    }
  }

  function create(container, options = {}) {
    const state = {
      data: null,
      overlay: null,
      tiles: null,         // polygons drawn at high zoom
      tileRange: null,     // [r0, r1, c0, c1] of the polygons drawn
      hover: null,
      selected: null,
      ready: false,
      pending: [],
      labelsBefore: undefined,
    };

    container.classList.add("survival-map");
    const mapElement = document.createElement("div");
    mapElement.className = "survival-map__canvas";
    const tooltip = document.createElement("div");
    tooltip.className = "survival-map__tooltip";
    tooltip.hidden = true;
    const status = document.createElement("div");
    status.className = "survival-map__status";
    status.textContent = "Loading the map…";
    container.append(mapElement, tooltip, status);

    let map = null;
    let overlay = null;

    // The base map style is fetched first; without network the scores are drawn on a plain background
    loadStyle(options.style === undefined ? BASE_STYLE : options.style).then(start);

    function start(style) {
      map = new maplibregl.Map({
        container: mapElement,
        style,
        bounds: FRANCE_BOUNDS,
        fitBoundsOptions: { padding: 24 },
        attributionControl: { compact: true },
        dragRotate: false,
        pitchWithRotate: false,
        maxZoom: 15,
        minZoom: 4,
      });
      map.touchZoomRotate.disableRotation();
      map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
      map.addControl(new FranceControl(() => fitFrance()), "top-right");
      map.addControl(new maplibregl.ScaleControl({ unit: "metric" }), "bottom-right");
      overlay = new deck.MapboxOverlay({ interleaved: true, layers: [] });
      map.addControl(overlay);
      bindEvents();
      map.on("load", () => {
        // Draw the scores under the place names, like other web maps do
        const firstLabels = (map.getStyle().layers || []).find((layer) => layer.type === "symbol");
        state.labelsBefore = firstLabels ? firstLabels.id : undefined;
        state.ready = true;
        state.pending.splice(0).forEach((action) => action());
        render();
      });
    }

    function whenReady(action) {
      if (state.ready) action();
      else state.pending.push(action);
    }

    function fitFrance() {
      whenReady(() => map.fitBounds(FRANCE_BOUNDS, { padding: 24, duration: 800 }));
    }

    // Exact 1 km squares around the view (with a margin, so small pans need no rebuild)
    function updateTiles() {
      const data = state.data;
      if (!data || !map || map.getZoom() < TILE_ZOOM) return;
      const bounds = map.getBounds();
      const west = bounds.getWest(), east = bounds.getEast(), south = bounds.getSouth(), north = bounds.getNorth();
      let r0 = Infinity, r1 = -Infinity, c0 = Infinity, c1 = -Infinity;
      for (const fx of [0, 0.5, 1]) {
        for (const fy of [0, 0.5, 1]) {
          const [row, col] = cellOf(west + (east - west) * fx, south + (north - south) * fy);
          r0 = Math.min(r0, row); r1 = Math.max(r1, row); c0 = Math.min(c0, col); c1 = Math.max(c1, col);
        }
      }
      const current = state.tileRange;
      if (current && r0 >= current[0] && r1 <= current[1] && c0 >= current[2] && c1 <= current[3]) return;
      const marginR = Math.ceil((r1 - r0) * 0.5) + 2;
      const marginC = Math.ceil((c1 - c0) * 0.5) + 2;
      r0 = Math.max(data.row0, r0 - marginR);
      r1 = Math.min(data.row0 + data.rows - 1, r1 + marginR);
      c0 = Math.max(data.col0, c0 - marginC);
      c1 = Math.min(data.col0 + data.cols - 1, c1 + marginC);
      if (r1 < r0 || c1 < c0) return;

      // Shared corners: (rows + 1) x (cols + 1) points, projected once
      const nr = r1 - r0 + 1, nc = c1 - c0 + 1;
      if (nr * nc > MAX_DRAWN_TILES * 2) return;
      const lon = new Float64Array((nr + 1) * (nc + 1));
      const lat = new Float64Array((nr + 1) * (nc + 1));
      for (let i = 0; i <= nr; i++) {
        const y = GRID_Y0 - (r0 + i) * CELL_M;
        for (let j = 0; j <= nc; j++) {
          const [a, b] = mollweideInverse(GRID_X0 + (c0 + j) * CELL_M, y);
          lon[i * (nc + 1) + j] = a;
          lat[i * (nc + 1) + j] = b;
        }
      }
      const tiles = [];
      for (let i = 0; i < nr && tiles.length < MAX_DRAWN_TILES; i++) {
        const base = (r0 + i - data.row0) * data.cols - data.col0;
        for (let j = 0; j < nc; j++) {
          const value = data.score[base + c0 + j];
          if (value === NO_TILE) continue;
          const p = [i * (nc + 1) + j, i * (nc + 1) + j + 1, (i + 1) * (nc + 1) + j + 1, (i + 1) * (nc + 1) + j];
          tiles.push({
            polygon: p.map((k) => [lon[k], lat[k]]),
            color: data.colors[value],
          });
        }
      }
      state.tiles = tiles;
      state.tileRange = [r0, r1, c0, c1];
    }

    function outline(cell, color, width, id) {
      return new deck.PathLayer({
        id,
        data: [{ path: cellCorners(cell[0], cell[1]) }],
        getPath: (d) => d.path,
        getColor: color,
        getWidth: width,
        widthUnits: "pixels",
        parameters: { depthTest: false },
        beforeId: state.labelsBefore,
      });
    }

    function render() {
      if (!overlay) return;
      const layers = [];
      const before = state.labelsBefore;
      if (options.baseLayers) layers.push(...options.baseLayers(before));
      if (state.overlay) {
        layers.push(new deck.BitmapLayer({
          id: "france-scores",
          image: state.overlay.image,
          bounds: state.overlay.bounds,
          opacity: 0.85,
          // Smooth (mipmaps) when zoomed out, sharp pixels when zoomed in
          textureParameters: { magFilter: "nearest" },
          beforeId: before,
        }));
      }
      if (state.tiles && map.getZoom() >= TILE_ZOOM) {
        layers.push(new deck.SolidPolygonLayer({
          id: "tiles",
          data: state.tiles,
          getPolygon: (d) => d.polygon,
          getFillColor: (d) => d.color,
          opacity: 0.9,
          beforeId: before,
        }));
      }
      if (state.selected) layers.push(outline(state.selected, [25, 80, 220, 255], 3, "selected"));
      if (state.hover) layers.push(outline(state.hover, [20, 20, 20, 230], 1.5, "hover"));
      if (options.topLayers) layers.push(...options.topLayers());
      overlay.setProps({ layers });
    }

    function showTooltip(point, info) {
      if (!info) {
        tooltip.hidden = true;
        return;
      }
      const place = info.departement ? `${info.commune} (${info.departement})` : info.commune;
      tooltip.innerHTML =
        `<b>${escapeHtml(place)}</b>` +
        `<div class="survival-map__score">Score <b>${info.score.toFixed(1)}</b> / 100</div>` +
        `<div>Water ${info.water} % · Food ${info.food} % · Population ${info.populationCapped ? "65,000+" : info.population.toLocaleString("en")}</div>` +
        `<div class="survival-map__hint">Click for details</div>`;
      tooltip.hidden = false;
      const width = container.clientWidth;
      const x = point.x + 14 + 240 > width ? point.x - 14 - 240 : point.x + 14;
      tooltip.style.left = `${Math.max(4, x)}px`;
      tooltip.style.top = `${Math.max(4, point.y + 14)}px`;
    }

    function bindEvents() {
      map.on("mousemove", (event) => {
        if (!state.data) return;
        const cell = cellOf(event.lngLat.lng, event.lngLat.lat);
        const info = tileInfo(state.data, cell[0], cell[1]);
        const key = info ? info.tile_id : null;
        if (key !== (state.hover ? state.hover[0] * 1000000 + state.hover[1] : null)) {
          state.hover = info ? cell : null;
          render();
        }
        map.getCanvas().style.cursor = info ? "pointer" : "";
        showTooltip(event.point, info);
      });
      map.on("mouseout", () => {
        state.hover = null;
        tooltip.hidden = true;
        render();
      });
      map.on("click", (event) => {
        if (!state.data) return;
        const cell = cellOf(event.lngLat.lng, event.lngLat.lat);
        const info = tileInfo(state.data, cell[0], cell[1]);
        if (!info) return;
        state.selected = cell;
        render();
        const center = mollweideInverse(GRID_X0 + (cell[1] + 0.5) * CELL_M, GRID_Y0 - (cell[0] + 0.5) * CELL_M);
        if (options.onSelect) options.onSelect(Object.assign(info, { longitude: center[0], latitude: center[1] }));
      });
      map.on("moveend", () => {
        updateTiles();
        render();
      });
      map.on("zoomend", render);
    }

    return {
      get map() {
        return map;
      },
      cellOf,
      tileInfo: (row, col) => (state.data ? tileInfo(state.data, row, col) : null),
      setData(data, overlayImage) {
        data.colors = Array.from({ length: 1001 }, (_, i) => scoreColor(i / 10, data.color_limit));
        state.data = data;
        state.overlay = overlayImage;
        state.tileRange = null;
        status.hidden = true;
        whenReady(() => {
          updateTiles();
          render();
        });
      },
      select(row, col) {
        state.selected = row == null ? null : [row, col];
        whenReady(render);
      },
      flyTo(longitude, latitude, zoom = 11) {
        whenReady(() => map.flyTo({ center: [longitude, latitude], zoom, duration: 1200 }));
      },
      fitFrance,
      showStatus(text) {
        status.textContent = text;
        status.hidden = !text;
      },
      render,
    };
  }

  // "Whole of France" button next to the zoom buttons
  class FranceControl {
    constructor(onClick) {
      this.onClick = onClick;
    }
    onAdd() {
      this.element = document.createElement("div");
      this.element.className = "maplibregl-ctrl maplibregl-ctrl-group";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "survival-map__france";
      button.title = "Show all of France";
      button.setAttribute("aria-label", "Show all of France");
      button.textContent = "FR";
      button.addEventListener("click", this.onClick);
      this.element.append(button);
      return this.element;
    }
    onRemove() {
      this.element.remove();
    }
  }

  window.SurvivalMap = { create, load, decode, cellOf, cellCorners, scoreColor, mollweideForward, mollweideInverse };
})();
