/**
 * cairn-log :: Interactive Static HTML Trip Journal Application (`app.js`)
 * Chapter-switched SPA with continuous "All Days" feed, CairnMap 2D route/bearing
 * viewport, synced elevation scrubber, GPS Status chip, and `?social=1` posting helper.
 */
(function () {
  "use strict";

  /** Escape `&`, `<`, `>`, `"`, and `'` for safe HTML text and attribute interpolation. */
  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  window.addEventListener("error", function (ev) {
    const box = document.getElementById("story-content");
    if (box && !box.children.length) {
      const msg = escapeHtml(ev && ev.message ? ev.message : "Unknown error");
      box.innerHTML = "<div class='prose-card'><h2>Journal Script Error</h2><p><code>" + msg + "</code></p></div>";
    }
  });

  const TRIP = window.CAIRN_TRIP;
  if (!TRIP || !Array.isArray(TRIP.days)) {
    document.getElementById("story-content").innerHTML =
      "<div class='prose-card'><h2>Journal Data Missing</h2><p>Could not load <code>data/trip_data.js</code>.</p></div>";
    return;
  }

  const DAY_PALETTE = [
    "#FF6B2B", "#22D3EE", "#FACC15", "#34D399",
    "#F472B6", "#60A5FA", "#FB923C", "#A3E635",
    "#C084FC", "#2DD4BF"
  ];

  const DEFAULT_BASEMAPS = {
    "Esri.Hybrid": {
      label: "Esri Topo/Satellite Hybrid",
      layers: [
        {
          url: "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
          maxNativeZoom: 18,
          attribution: "Basemap: Esri World Imagery & Places"
        },
        {
          url: "https://services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
          maxNativeZoom: 18,
          zIndex: 2
        }
      ]
    },
    "USGS.USTopo": {
      label: "USGS US Topo",
      layers: [
        {
          url: "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}",
          maxNativeZoom: 16,
          attribution: "Basemap: USGS The National Map (US Topo)"
        }
      ]
    },
    "USGS.USImagery": {
      label: "USGS Orthoimagery",
      layers: [
        {
          url: "https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}",
          maxNativeZoom: 16,
          attribution: "Basemap: USGS The National Map (Orthoimagery)"
        }
      ]
    },
    "OpenTopoMap": {
      label: "OpenTopoMap",
      layers: [
        {
          url: "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
          maxNativeZoom: 17,
          attribution: "Basemap: OpenTopoMap (CC-BY-SA) / OSM"
        }
      ]
    },
    "Offline.Grid": {
      label: "Offline Coordinate Grid",
      layers: [
        {
          isGrid: true,
          attribution: "Offline Coordinate Graticule (WGS84)"
        }
      ]
    }
  };

  const BASEMAPS = (TRIP.basemaps && typeof TRIP.basemaps === "object" && Object.keys(TRIP.basemaps).length > 0)
    ? TRIP.basemaps
    : DEFAULT_BASEMAPS;

  const params = new URLSearchParams(window.location.search);
  const isSocialMode = params.get("social") === "1" || params.get("social") === "true";

  const state = {
    chapter: "overview",       // "overview" | "all" | "Day01" ...
    activeUnitId: null,
    showGpsStatus: Boolean(TRIP.settings && TRIP.settings.show_gps_status_default !== false),
    searchQuery: "",
    activeTag: null,
    hidePosted: false,
    mobileFiltersOpen: false,
    basemapKey: (TRIP.settings && BASEMAPS[TRIP.settings.default_basemap])
      ? TRIP.settings.default_basemap
      : "Esri.Hybrid",
    lightboxItems: [],
    lightboxIdx: -1,
    activeBounds: null,
    elePoints: [],
    pinMarkersByKey: new Map(),
    wedgeLayersByKey: new Map(),
    unitObserver: null
  };

  const dayById = new Map();
  const unitById = new Map();
  const allUnits = [];
  TRIP.days.forEach(function (d, idx) {
    d._color = DAY_PALETTE[idx % DAY_PALETTE.length];
    dayById.set(d.day_id.toLowerCase(), d);
    (d.units || []).forEach(function (u) {
      u._day = d;
      unitById.set(u.unit_id.toLowerCase(), u);
      allUnits.push(u);
    });
  });

  /** Percent-encode `#` and `?` inside relative asset paths for `file://` and `https://` loads. */
  function safeAssetUrl(rel) {
    if (!rel) return "";
    return String(rel).replace(/#/g, "%23").replace(/\?/g, "%3F");
  }

  /** Normalize a tag token to a single leading `#` display label (avoiding `##tag`). */
  function formatHashtagLabel(tag) {
    let clean = String(tag == null ? "" : tag).trim().replace(/^#+/, "");
    return clean ? "#" + clean : "";
  }

  /** Convert inline Markdown backticks, bold (`**`), and italics (`*`) to escaped HTML. */
  function formatInlineMarkdown(text) {
    let s = escapeHtml(text);
    let codeSpans = [];
    s = s.replace(/`([^`]+)`/g, function (_m, inner) {
      let idx = codeSpans.length;
      codeSpans.push("<code>" + inner + "</code>");
      return "\u0000CODE" + idx + "\u0000";
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
    s = s.replace(/\u0000CODE(\d+)\u0000/g, function (_m, idxStr) {
      return codeSpans[parseInt(idxStr, 10)] || "";
    });
    return s;
  }

  /** Render multi-paragraph Markdown prose, `###` subheadings, and bullet lists to HTML. */
  function renderMarkdownBlocks(md) {
    if (!md || !String(md).trim()) return "";
    let lines = String(md).replace(/\r\n/g, "\n").split("\n");
    let html = [];
    let para = [];
    let listItems = [];

    /** Flush accumulated paragraph lines into `<p>...</p>` HTML output. */
    function flushPara() {
      if (para.length) {
        html.push("<p>" + formatInlineMarkdown(para.join(" ")) + "</p>");
        para = [];
      }
    }
    /** Flush accumulated Markdown list items into `<ul><li>...</li></ul>` HTML output. */
    function flushList() {
      if (listItems.length) {
        html.push("<ul>" + listItems.map(function (li) {
          return "<li>" + formatInlineMarkdown(li) + "</li>";
        }).join("") + "</ul>");
        listItems = [];
      }
    }

    for (let i = 0; i < lines.length; i++) {
      let trimmed = lines[i].trim();
      if (!trimmed) {
        flushPara();
        flushList();
        continue;
      }
      let mList = trimmed.match(/^[-*]\s+(.*)$/);
      if (mList) {
        flushPara();
        listItems.push(mList[1]);
      } else if (trimmed.startsWith("### ")) {
        flushPara();
        flushList();
        html.push("<h4>" + formatInlineMarkdown(trimmed.slice(4)) + "</h4>");
      } else {
        flushList();
        para.push(trimmed);
      }
    }
    flushPara();
    flushList();
    return html.join("");
  }

  /** Build the per-trip `localStorage` key tracking `?social=1` posted status for `unitId`. */
  function postedStorageKey(unitId) {
    return "cairn_posted_" + (TRIP.trip_slug || "trip") + "_" + unitId;
  }

  /** Return `true` when `unitId` is marked posted in browser `localStorage`. */
  function isUnitPosted(unitId) {
    try {
      return localStorage.getItem(postedStorageKey(unitId)) === "1";
    } catch (_e) {
      return false;
    }
  }

  /** Persist or clear the `?social=1` posted state for `unitId` in `localStorage`. */
  function setUnitPosted(unitId, val) {
    try {
      if (val) localStorage.setItem(postedStorageKey(unitId), "1");
      else localStorage.removeItem(postedStorageKey(unitId));
    } catch (_e) {}
  }

  /** Filter `unit.media` according to the active `GPS Status` telemetry toggle. */
  function visibleMediaForUnit(unit) {
    return (unit.media || []).filter(function (m) {
      if (!state.showGpsStatus && m.is_gps_status) return false;
      return true;
    });
  }

  /** Return `true` when `unit` satisfies search text, active tag, and social posted filters. */
  function unitMatchesFilters(unit) {
    if (isSocialMode && state.hidePosted && isUnitPosted(unit.unit_id)) {
      return false;
    }
    if (state.activeTag) {
      let want = state.activeTag.toLowerCase();
      let hasTag = (unit.tags || []).some(function (t) { return t.toLowerCase() === want; });
      if (!hasTag) return false;
    }
    let q = state.searchQuery.trim().toLowerCase();
    if (!q) return true;
    let blobParts = [
      unit.unit_id,
      unit.title || "",
      unit.location || "",
      unit.story || "",
      (unit.tags || []).join(" ")
    ];
    (unit.media || []).forEach(function (m) {
      if (state.showGpsStatus || !m.is_gps_status) {
        blobParts.push(m.filename || "", m.caption || "");
      }
    });
    return blobParts.join(" ").toLowerCase().indexOf(q) !== -1;
  }

  /** Count matching story units (or summary hits) within `day` when a filter is active. */
  function countDayMatches(day) {
    let q = state.searchQuery.trim().toLowerCase();
    let hasFilter = Boolean(q || state.activeTag || (isSocialMode && state.hidePosted));
    if (!hasFilter) return 0;
    let cnt = 0;
    (day.units || []).forEach(function (u) {
      if (unitMatchesFilters(u)) cnt++;
    });
    if (q && (day.summary || "").toLowerCase().indexOf(q) !== -1 && cnt === 0) {
      cnt = 1;
    }
    return cnt;
  }

  // Initialize CairnMap 2D Viewport
  let map = CairnMap.map("cairn-map", {
    center: TRIP.center || [36.06, -112.14],
    zoom: 12,
    minZoom: 3,
    maxZoom: 19
  });

  let baseLayerGroup = CairnMap.layerGroup().addTo(map);
  let routeLayerGroup = CairnMap.layerGroup().addTo(map);
  let wedgeLayerGroup = CairnMap.layerGroup().addTo(map);
  let markerLayerGroup = CairnMap.layerGroup().addTo(map);
  let scrubMarker = null;

  /** Switch the active `CairnMap` tile/grid layers to basemap preset `key`. */
  function applyBasemap(key) {
    let preset = BASEMAPS[key] || BASEMAPS["Esri.Hybrid"];
    state.basemapKey = key;
    baseLayerGroup.clearLayers();
    preset.layers.forEach(function (ldef) {
      if (ldef.isGrid) {
        baseLayerGroup.addLayer(CairnMap.gridLayer({ attribution: ldef.attribution }));
      } else {
        baseLayerGroup.addLayer(CairnMap.tileLayer(ldef.url, {
          maxZoom: 19,
          maxNativeZoom: ldef.maxNativeZoom || 18,
          attribution: ldef.attribution || "",
          zIndex: ldef.zIndex || 1
        }));
      }
    });
  }

  /** Populate the top-right basemap `<select>` control from `BASEMAPS`. */
  function buildBasemapSelector() {
    let slot = map.getTopRightControlSlot();
    let sel = document.createElement("select");
    sel.className = "cairn-map-basemap-select";
    sel.setAttribute("aria-label", "Choose map basemap");
    Object.keys(BASEMAPS).forEach(function (k) {
      let opt = document.createElement("option");
      opt.value = k;
      opt.textContent = BASEMAPS[k].label;
      if (k === state.basemapKey) opt.selected = true;
      sel.appendChild(opt);
    });
    sel.addEventListener("change", function () {
      applyBasemap(sel.value);
    });
    slot.appendChild(sel);
  }

  buildBasemapSelector();
  applyBasemap(state.basemapKey);

  map.on("resetview", function () {
    if (state.activeBounds && state.activeBounds.isValid()) {
      map.flyToBounds(state.activeBounds, { padding: [42, 42], maxZoom: 16.8 });
    }
  });

  /** Project a spherical great-circle destination `[lat, lng]` at `bearingDeg` and `distMeters`. */
  function destinationLatLng(lat, lng, bearingDeg, distMeters) {
    let R = 6371000.0;
    let brng = (bearingDeg * Math.PI) / 180.0;
    let phi1 = (lat * Math.PI) / 180.0;
    let lam1 = (lng * Math.PI) / 180.0;
    let dDivR = distMeters / R;
    let phi2 = Math.asin(
      Math.sin(phi1) * Math.cos(dDivR) + Math.cos(phi1) * Math.sin(dDivR) * Math.cos(brng)
    );
    let lam2 = lam1 + Math.atan2(
      Math.sin(brng) * Math.sin(dDivR) * Math.cos(phi1),
      Math.cos(dDivR) - Math.sin(phi1) * Math.sin(phi2)
    );
    return [(phi2 * 180.0) / Math.PI, (lam2 * 180.0) / Math.PI];
  }

  /** Construct a 44-degree camera field-of-view wedge polygon centered on `bearingDeg`. */
  function buildWedgePolygon(lat, lng, bearingDeg, radiusMeters) {
    let halfAngle = 22.0;
    let steps = 6;
    let pts = [[lat, lng]];
    for (let i = 0; i <= steps; i++) {
      let ang = bearingDeg - halfAngle + (2 * halfAngle * i) / steps;
      pts.push(destinationLatLng(lat, lng, ang, radiusMeters));
    }
    return pts;
  }

  /** Return `true` when the viewport matches the `<= 960px` mobile split-pane breakpoint. */
  function isMobileViewport() {
    return Boolean(window.matchMedia && window.matchMedia("(max-width: 960px)").matches);
  }

  /** Toggle between the mobile `story` and `map` panes and refresh map/canvas geometry. */
  function setMobilePane(paneName) {
    let showMap = paneName === "map";
    let ws = document.getElementById("workspace");
    if (ws) ws.classList.toggle("mobile-show-map", showMap);
    document.querySelectorAll(".mob-btn").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-pane") === (showMap ? "map" : "story"));
    });
    if (showMap) {
      map.invalidateSize();
      requestAnimationFrame(function () {
        map.invalidateSize();
        renderElevationProfile(null);
      });
    }
  }

  /** Update the floating map context pill label. */
  function setMapContextPill(text) {
    let el = document.getElementById("map-context-pill");
    if (el) el.textContent = text || "";
  }

  /** Synchronize route tracks, camera viewing wedges, pins, and bounds with `state`. */
  function renderMapForState(fly) {
    routeLayerGroup.clearLayers();
    wedgeLayerGroup.clearLayers();
    markerLayerGroup.clearLayers();
    state.pinMarkersByKey.clear();
    state.wedgeLayersByKey.clear();

    let bounds = CairnMap.latLngBounds();

    if (state.chapter === "overview") {
      TRIP.days.forEach(function (d) {
        let coords = (d.track || []).map(function (p) { return [p[0], p[1]]; });
        if (!coords.length) return;
        coords.forEach(function (c) { bounds.extend(c); });
        routeLayerGroup.addLayer(CairnMap.polyline(coords, {
          color: "#0b111a",
          weight: 6.5,
          opacity: 0.72
        }));
        let line = CairnMap.polyline(coords, {
          color: d._color,
          weight: 4.0,
          opacity: 0.95,
          interactive: true
        });
        line.on("click", function () {
          navigateToHash("#" + d.day_id);
        });
        routeLayerGroup.addLayer(line);

        let startPt = coords[0];
        let endPt = coords[coords.length - 1];
        let mStart = CairnMap.marker(startPt, {
          title: d.day_id + " (" + d.date + "): " + d.route_title,
          icon: CairnMap.divIcon({
            html: "<div class='cairn-pin unit-pin' style='border-color:" + d._color + "'>D" + d.day_num + "</div>"
          })
        });
        mStart.on("click", function () { navigateToHash("#" + d.day_id); });
        markerLayerGroup.addLayer(mStart);
        bounds.extend(endPt);
      });
      setMapContextPill(TRIP.title + " · All " + TRIP.days.length + " Day Route Tracks");
    } else {
      let daysToDraw = state.chapter === "all"
        ? TRIP.days
        : [dayById.get(state.chapter.toLowerCase())].filter(Boolean);

      let activeUnit = state.activeUnitId ? unitById.get(state.activeUnitId.toLowerCase()) : null;
      let focusBounds = CairnMap.latLngBounds();

      daysToDraw.forEach(function (d) {
        let coords = (d.track || []).map(function (p) { return [p[0], p[1]]; });
        if (coords.length) {
          coords.forEach(function (c) { bounds.extend(c); });
          routeLayerGroup.addLayer(CairnMap.polyline(coords, {
            color: "#0b111a",
            weight: 6,
            opacity: 0.65
          }));
          routeLayerGroup.addLayer(CairnMap.polyline(coords, {
            color: state.chapter === "all" ? d._color : "#94a3b8",
            weight: 3.4,
            opacity: state.chapter === "all" ? 0.78 : 0.7
          }));

          if (daysToDraw.length === 1) {
            markerLayerGroup.addLayer(CairnMap.marker(coords[0], {
              title: "Day Start",
              icon: CairnMap.divIcon({ html: "<div class='cairn-terminal-pin start-pin'>S</div>" })
            }));
            markerLayerGroup.addLayer(CairnMap.marker(coords[coords.length - 1], {
              title: "Day End",
              icon: CairnMap.divIcon({ html: "<div class='cairn-terminal-pin end-pin'>E</div>" })
            }));
          }
        }

        (d.units || []).forEach(function (u) {
          if (!unitMatchesFilters(u)) return;
          let isFocusedUnit = activeUnit && activeUnit.unit_id === u.unit_id;
          if (Array.isArray(u.track) && u.track.length >= 2) {
            let uCoords = u.track.map(function (p) { return [p[0], p[1]]; });
            if (isFocusedUnit) {
              uCoords.forEach(function (c) { focusBounds.extend(c); });
              routeLayerGroup.addLayer(CairnMap.polyline(uCoords, {
                color: "#0b111a",
                weight: 8,
                opacity: 0.82
              }));
              routeLayerGroup.addLayer(CairnMap.polyline(uCoords, {
                color: "#FF6B2B",
                weight: 5,
                opacity: 1.0
              }));
            }
          }

          let visMedia = visibleMediaForUnit(u);
          let showIndividualPins = isFocusedUnit || (daysToDraw.length === 1 && (d.units || []).length <= 1);
          if (showIndividualPins) {
            visMedia.forEach(function (m) {
              if (!Number.isFinite(m.lat) || !Number.isFinite(m.lon)) return;
              bounds.extend([m.lat, m.lon]);
              if (isFocusedUnit) focusBounds.extend([m.lat, m.lon]);

              let key = u.unit_id + "/" + (m.filename || m.index);
              if (Number.isFinite(m.bearing_deg)) {
                let baseOp = isFocusedUnit ? 0.72 : 0.35;
                let baseFillOp = isFocusedUnit ? 0.24 : 0.10;
                let wedgePts = buildWedgePolygon(m.lat, m.lon, m.bearing_deg, isFocusedUnit ? 140 : 95);
                let wedge = CairnMap.polygon(wedgePts, {
                  color: "#FACC15",
                  weight: 1.2,
                  opacity: baseOp,
                  fillColor: "#FACC15",
                  fillOpacity: baseFillOp
                });
                wedgeLayerGroup.addLayer(wedge);
                state.wedgeLayersByKey.set(key, {
                  layer: wedge,
                  baseOpacity: baseOp,
                  baseFillOpacity: baseFillOp
                });
              }

              let pinCls = "cairn-pin";
              if (m.kind === "video") pinCls += " video-pin";
              else if (m.is_gps_status) pinCls += " gps-pin";
              if (isFocusedUnit) pinCls += " pin-active-unit";
              let label = m.kind === "video" ? "▶" + m.index : String(m.index);
              let marker = CairnMap.marker([m.lat, m.lon], {
                zIndexOffset: isFocusedUnit ? 300 : 0,
                title: u.unit_id + " #" + String(m.index).padStart(2, "0") + " — " + m.filename,
                icon: CairnMap.divIcon({ html: "<div class='" + pinCls + "'>" + escapeHtml(label) + "</div>" })
              });
              marker.on("click", function () {
                openLightboxForUnitItem(u, m);
              });
              markerLayerGroup.addLayer(marker);
              state.pinMarkersByKey.set(key, marker);
            });
          } else if (u.center && Number.isFinite(u.center[0])) {
            let uMarker = CairnMap.marker(u.center, {
              title: u.unit_id + ": " + (u.title || ""),
              icon: CairnMap.divIcon({
                html: "<div class='cairn-pin unit-pin'>" + escapeHtml(u.unit_id.replace("Day", "D")) + "</div>"
              })
            });
            uMarker.on("click", function () {
              scrollToUnitCard(u.unit_id, true);
            });
            markerLayerGroup.addLayer(uMarker);
          }
        });
      });

      if (activeUnit) {
        setMapContextPill(activeUnit.unit_id + " · " + (activeUnit.title || activeUnit._day.route_title));
      } else if (daysToDraw.length === 1) {
        let d0 = daysToDraw[0];
        setMapContextPill(d0.day_id + " (" + d0.date + ") · " + d0.route_title);
      } else {
        setMapContextPill("All Days Continuous Feed · Scroll to track progress");
      }

      if (activeUnit && focusBounds.isValid() && fly === "unit") {
        state.activeBounds = focusBounds;
        map.flyToBounds(focusBounds, { padding: [46, 46], maxZoom: 17.0 });
        renderElevationProfile();
        return;
      }
    }

    if (bounds.isValid()) {
      state.activeBounds = bounds;
      if (fly) {
        map.flyToBounds(bounds, { padding: [42, 42], maxZoom: 16.5 });
      }
    }
    renderElevationProfile();
  }

  /** Highlight or unhighlight the map pin and camera FOV wedge for `(unitId, itemKey)`. */
  function highlightMediaOnMap(unitId, itemKey, active) {
    let key = unitId + "/" + itemKey;
    let marker = state.pinMarkersByKey.get(key);
    if (marker && marker.getElement()) {
      let pin = marker.getElement().querySelector(".cairn-pin");
      if (pin) pin.classList.toggle("pin-active", Boolean(active));
    }
    let wedgeEntry = state.wedgeLayersByKey.get(key);
    if (wedgeEntry && wedgeEntry.layer) {
      wedgeEntry.layer.setStyle({
        opacity: active ? 0.95 : wedgeEntry.baseOpacity,
        fillOpacity: active ? 0.42 : wedgeEntry.baseFillOpacity,
        weight: active ? 2.2 : 1.2
      });
      if (active) wedgeEntry.layer.bringToFront();
    }
  }

  // Interactive Elevation Profile Scrubber
  let eleCanvas = document.getElementById("ele-canvas");
  let eleReadout = document.getElementById("ele-readout");
  let eleTitle = document.getElementById("ele-title");

  /** Assemble the active chapter or full-trip `[mile, elevation_ft]` series for scrubbing. */
  function buildElevationSeries() {
    let pts = [];
    if (state.chapter === "overview" || state.chapter === "all") {
      let mileOffset = 0.0;
      TRIP.days.forEach(function (d) {
        let trk = d.track || [];
        trk.forEach(function (p) {
          if (p[2] != null) {
            pts.push({
              lat: p[0],
              lon: p[1],
              ele: p[2],
              mi: mileOffset + (p[3] || 0),
              dayMi: p[3] || 0,
              grade: p[4] || 0,
              time: p[5] || "",
              dayId: d.day_id
            });
          }
        });
        mileOffset += d.distance_mi || (trk.length ? (trk[trk.length - 1][3] || 0) : 0);
      });
      eleTitle.textContent = "Trip Elevation Profile (" + TRIP.days.length + " Days)";
    } else {
      let d = dayById.get(state.chapter.toLowerCase());
      if (d && Array.isArray(d.track)) {
        d.track.forEach(function (p) {
          if (p[2] != null) {
            pts.push({
              lat: p[0],
              lon: p[1],
              ele: p[2],
              mi: p[3] || 0,
              dayMi: p[3] || 0,
              grade: p[4] || 0,
              time: p[5] || "",
              dayId: d.day_id
            });
          }
        });
        eleTitle.textContent = d.day_id + " Elevation" + (d.distance_mi != null ? " (" + d.distance_mi.toFixed(2) + " mi)" : "");
      }
    }
    state.elePoints = pts;
  }

  /** Draw the high-DPI elevation profile canvas, unit highlight band, and hover crosshair. */
  function renderElevationProfile(hoverIdx) {
    buildElevationSeries();
    let pts = state.elePoints;
    let stage = document.getElementById("elevation-stage");
    if (!pts.length) {
      stage.classList.add("hidden");
      return;
    }
    stage.classList.remove("hidden");

    let rect = eleCanvas.parentElement.getBoundingClientRect();
    let w = Math.max(240, rect.width || 480);
    let h = Math.max(88, rect.height || 118);
    let dpr = window.devicePixelRatio || 1;
    eleCanvas.width = Math.round(w * dpr);
    eleCanvas.height = Math.round(h * dpr);
    let ctx = eleCanvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    let padL = 46, padR = 14, padT = 10, padB = 20;
    let plotW = Math.max(40, w - padL - padR);
    let plotH = Math.max(30, h - padT - padB);

    let minMi = pts[0].mi;
    let maxMi = Math.max(minMi + 0.05, pts[pts.length - 1].mi);
    let minEle = Infinity, maxEle = -Infinity;
    for (let i = 0; i < pts.length; i++) {
      if (pts[i].ele < minEle) minEle = pts[i].ele;
      if (pts[i].ele > maxEle) maxEle = pts[i].ele;
    }
    let eleSpan = Math.max(120, maxEle - minEle);
    minEle = Math.floor((minEle - eleSpan * 0.08) / 50) * 50;
    maxEle = Math.ceil((maxEle + eleSpan * 0.08) / 50) * 50;

    /** Map cumulative route mileage `mi` to canvas horizontal pixel coordinate. */
    function xOf(mi) { return padL + ((mi - minMi) / (maxMi - minMi)) * plotW; }
    /** Map elevation `ele` (feet) to canvas vertical pixel coordinate. */
    function yOf(ele) { return padT + (1.0 - (ele - minEle) / Math.max(1, maxEle - minEle)) * plotH; }

    let isLight = document.documentElement.getAttribute("data-theme") === "light";
    let gridColor = isLight ? "rgba(51,65,85,0.14)" : "rgba(148,163,184,0.15)";
    let labelColor = isLight ? "#475569" : "#94a3b8";

    ctx.strokeStyle = gridColor;
    ctx.fillStyle = labelColor;
    ctx.lineWidth = 1;
    ctx.font = "10px ui-monospace, SFMono-Regular, Consolas, monospace";

    for (let g = 0; g <= 2; g++) {
      let eVal = minEle + ((maxEle - minEle) * g) / 2.0;
      let gy = yOf(eVal);
      ctx.beginPath();
      ctx.moveTo(padL, gy);
      ctx.lineTo(padL + plotW, gy);
      ctx.stroke();
      ctx.fillText(Math.round(eVal).toLocaleString() + "'", 2, gy + 3);
    }

    // Active unit shaded band when inside a single-day view
    let activeUnit = state.activeUnitId ? unitById.get(state.activeUnitId.toLowerCase()) : null;
    if (activeUnit && state.chapter.toLowerCase() === activeUnit._day.day_id.toLowerCase()) {
      if (activeUnit.mile_start_num != null && activeUnit.mile_end_num != null) {
        let ux0 = xOf(activeUnit.mile_start_num);
        let ux1 = Math.max(ux0 + 3, xOf(activeUnit.mile_end_num));
        ctx.fillStyle = "rgba(255, 107, 43, 0.20)";
        ctx.fillRect(ux0, padT, ux1 - ux0, plotH);
      }
    }

    // Area fill + stroke
    ctx.beginPath();
    for (let j = 0; j < pts.length; j++) {
      let px = xOf(pts[j].mi);
      let py = yOf(pts[j].ele);
      if (j === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
    ctx.strokeStyle = "#FF6B2B";
    ctx.lineWidth = 2.0;
    ctx.stroke();

    ctx.lineTo(xOf(pts[pts.length - 1].mi), padT + plotH);
    ctx.lineTo(xOf(pts[0].mi), padT + plotH);
    ctx.closePath();
    let grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
    grad.addColorStop(0, "rgba(255, 107, 43, 0.34)");
    grad.addColorStop(1, "rgba(255, 107, 43, 0.03)");
    ctx.fillStyle = grad;
    ctx.fill();

    // X-axis mile ticks
    let tickCount = 5;
    for (let t = 0; t <= tickCount; t++) {
      let mVal = minMi + ((maxMi - minMi) * t) / tickCount;
      let tx = xOf(mVal);
      ctx.fillStyle = labelColor;
      ctx.fillText(mVal.toFixed(1) + " mi", Math.min(w - 38, Math.max(padL, tx - 14)), h - 4);
    }

    if (hoverIdx != null && pts[hoverIdx]) {
      let hp = pts[hoverIdx];
      let hx = xOf(hp.mi);
      let hy = yOf(hp.ele);
      ctx.strokeStyle = "#38bdf8";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(hx, padT);
      ctx.lineTo(hx, padT + plotH);
      ctx.stroke();

      ctx.fillStyle = "#38bdf8";
      ctx.beginPath();
      ctx.arc(hx, hy, 4.2, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  /** Scrub the elevation profile and synchronized map marker at viewport `clientX`. */
  function handleElevationScrub(clientX, isClick) {
    let pts = state.elePoints;
    if (!pts.length) return;
    let rect = eleCanvas.getBoundingClientRect();
    let padL = 46, padR = 14;
    let plotW = Math.max(40, rect.width - padL - padR);
    let frac = Math.max(0, Math.min(1, (clientX - rect.left - padL) / plotW));
    let targetMi = pts[0].mi + frac * (pts[pts.length - 1].mi - pts[0].mi);

    let bestIdx = 0;
    let bestDiff = Infinity;
    for (let i = 0; i < pts.length; i++) {
      let d = Math.abs(pts[i].mi - targetMi);
      if (d < bestDiff) {
        bestDiff = d;
        bestIdx = i;
      }
    }
    let p = pts[bestIdx];
    renderElevationProfile(bestIdx);
    let gradeStr = (p.grade >= 0 ? "+" : "") + p.grade.toFixed(1) + "%";
    let timeBit = p.time ? " · " + p.time + " " + (TRIP.tz_label || "") : "";
    eleReadout.textContent =
      p.dayId + " · mi " + p.dayMi.toFixed(2) + " · " + Math.round(p.ele).toLocaleString() + " ft · " + gradeStr + timeBit;

    if (!scrubMarker) {
      scrubMarker = CairnMap.marker([p.lat, p.lon], {
        zIndexOffset: 900,
        icon: CairnMap.divIcon({ html: "<div class='cairn-scrub-dot'></div>" })
      });
    } else {
      scrubMarker.setLatLng([p.lat, p.lon]);
    }
    map.addLayer(scrubMarker);

    if (isClick) {
      let day = dayById.get(p.dayId.toLowerCase());
      if (day) {
        let bestUnit = null;
        let bestUDist = Infinity;
        (day.units || []).forEach(function (u) {
          let m0 = u.mile_start_num != null ? u.mile_start_num : 0;
          let m1 = u.mile_end_num != null ? u.mile_end_num : m0;
          let dist = p.dayMi < m0 ? (m0 - p.dayMi) : (p.dayMi > m1 ? (p.dayMi - m1) : 0);
          if (dist < bestUDist) {
            bestUDist = dist;
            bestUnit = u;
          }
        });
        if (bestUnit) {
          if (state.chapter !== "all" && state.chapter.toLowerCase() !== day.day_id.toLowerCase()) {
            navigateToHash("#" + bestUnit.unit_id);
          } else {
            scrollToUnitCard(bestUnit.unit_id, true);
          }
        }
      }
    }
  }

  eleCanvas.addEventListener("mousemove", function (e) {
    handleElevationScrub(e.clientX, false);
  });
  eleCanvas.addEventListener("mouseleave", function () {
    if (scrubMarker) map.removeLayer(scrubMarker);
    eleReadout.textContent = "Hover or drag chart to scrub route";
    renderElevationProfile(null);
  });
  eleCanvas.addEventListener("click", function (e) {
    handleElevationScrub(e.clientX, !isMobileViewport());
  });

  let eleTouchStartX = 0;
  let eleTouchMoved = false;
  eleCanvas.addEventListener("touchstart", function (e) {
    if (e.touches && e.touches.length === 1) {
      e.preventDefault();
      eleTouchStartX = e.touches[0].clientX;
      eleTouchMoved = false;
      handleElevationScrub(eleTouchStartX, false);
    }
  }, { passive: false });
  eleCanvas.addEventListener("touchmove", function (e) {
    if (e.touches && e.touches.length === 1) {
      e.preventDefault();
      let cx = e.touches[0].clientX;
      if (Math.abs(cx - eleTouchStartX) > 6) eleTouchMoved = true;
      handleElevationScrub(cx, false);
    }
  }, { passive: false });
  eleCanvas.addEventListener("touchend", function (e) {
    if (!eleTouchMoved && e.changedTouches && e.changedTouches.length === 1) {
      handleElevationScrub(e.changedTouches[0].clientX, !isMobileViewport());
    }
  });

  // Topbar & Filter Rendering
  document.getElementById("trip-title").textContent = TRIP.title || TRIP.trip_slug;
  document.getElementById("trip-subtitle").textContent = TRIP.date_span || "";

  let gpsCount = 0;
  allUnits.forEach(function (u) {
    (u.media || []).forEach(function (m) {
      if (m.is_gps_status) gpsCount++;
    });
  });
  let gpsToggleBtn = document.getElementById("gps-toggle");
  document.getElementById("gps-count-badge").textContent = String(gpsCount);
  if (gpsCount === 0) {
    gpsToggleBtn.classList.add("hidden");
  }

  /** Refresh filter badge counts, `GPS Status` toggle state, and `?social=1` progress text. */
  function syncFilterButtons() {
    gpsToggleBtn.classList.toggle("active", state.showGpsStatus);
    gpsToggleBtn.setAttribute("aria-pressed", state.showGpsStatus ? "true" : "false");

    let tagBtn = document.getElementById("tags-toggle");
    let badge = document.getElementById("active-tag-badge");
    if (state.activeTag) {
      tagBtn.classList.add("active");
      badge.textContent = "· " + state.activeTag;
    } else {
      tagBtn.classList.remove("active");
      badge.textContent = TRIP.all_tags && TRIP.all_tags.length ? String(TRIP.all_tags.length) : "";
    }
    if (!TRIP.all_tags || !TRIP.all_tags.length) {
      tagBtn.classList.add("hidden");
    }

    let mobFilterBtn = document.getElementById("mobile-filter-toggle");
    let mobFilterBadge = document.getElementById("mobile-filter-badge");
    if (mobFilterBtn && mobFilterBadge) {
      let activeFilters = (state.searchQuery.trim() ? 1 : 0) +
        (state.activeTag ? 1 : 0) +
        ((!state.showGpsStatus && gpsCount > 0) ? 1 : 0);
      mobFilterBtn.classList.toggle("active", state.mobileFiltersOpen || activeFilters > 0);
      mobFilterBtn.setAttribute("aria-expanded", state.mobileFiltersOpen ? "true" : "false");
      mobFilterBadge.textContent = activeFilters > 0 ? String(activeFilters) : "";
    }

    if (isSocialMode) {
      let banner = document.getElementById("social-banner");
      banner.classList.remove("hidden");
      let postedCnt = allUnits.filter(function (u) { return isUnitPosted(u.unit_id); }).length;
      document.getElementById("social-progress-text").textContent =
        "Posted " + postedCnt + " / " + allUnits.length + " story units";
    }
  }

  /** Render `Overview`, `Day N`, and `All Days` navigation tabs with active filter hit badges. */
  function renderChapterTabs() {
    let nav = document.getElementById("chapter-tabs");
    nav.innerHTML = "";

    /** Create a single chapter tab `<button>` with optional active-filter count pill. */
    function makeTab(id, label, extraCls, hitCount) {
      let btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chapter-tab" + (extraCls ? " " + extraCls : "");
      if (state.chapter.toLowerCase() === id.toLowerCase()) btn.classList.add("active");
      btn.innerHTML = escapeHtml(label) + (hitCount > 0 ? "<span class='tab-hit-dot'>" + hitCount + "</span>" : "");
      btn.addEventListener("click", function () {
        navigateToHash("#" + id);
      });
      nav.appendChild(btn);
    }

    makeTab("overview", "Overview", "", 0);
    TRIP.days.forEach(function (d) {
      let hits = countDayMatches(d);
      makeTab(d.day_id, "Day " + d.day_num, "", hits);
    });
    if (TRIP.days.length > 1) {
      let totalHits = TRIP.days.reduce(function (acc, d) { return acc + countDayMatches(d); }, 0);
      makeTab("all", "All Days", "all-days-tab", totalHits);
    }
    let activeTabEl = nav.querySelector(".chapter-tab.active");
    if (activeTabEl && nav.scrollWidth > nav.clientWidth) {
      nav.scrollLeft = Math.max(0, activeTabEl.offsetLeft - (nav.clientWidth - activeTabEl.offsetWidth) / 2);
    }
  }

  /** Render the collapsible `#tag` filter drawer sorted by tag frequency. */
  function renderTagDrawer() {
    let drawer = document.getElementById("tag-drawer");
    drawer.innerHTML = "";
    if (!TRIP.all_tags || !TRIP.all_tags.length) return;

    if (state.activeTag) {
      let clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "tag-pill active";
      clearBtn.textContent = "✕ Clear: " + state.activeTag;
      clearBtn.addEventListener("click", function () {
        state.activeTag = null;
        renderAll(false);
      });
      drawer.appendChild(clearBtn);
    }

    TRIP.all_tags.forEach(function (t) {
      let pill = document.createElement("button");
      pill.type = "button";
      pill.className = "tag-pill" + (state.activeTag === t.tag ? " active" : "");
      pill.textContent = formatHashtagLabel(t.tag) + " (" + t.count + ")";
      pill.addEventListener("click", function () {
        state.activeTag = state.activeTag === t.tag ? null : t.tag;
        renderAll(false);
      });
      drawer.appendChild(pill);
    });
  }

  /** Display or hide the active search/tag filter summary banner with one-click reset. */
  function renderSearchBanner() {
    let banner = document.getElementById("search-banner");
    let q = state.searchQuery.trim();
    if (!q && !state.activeTag) {
      banner.classList.add("hidden");
      return;
    }
    let matchedUnits = allUnits.filter(unitMatchesFilters);
    let parts = [];
    if (q) parts.push("query \"" + escapeHtml(q) + "\"");
    if (state.activeTag) parts.push("tag \"" + escapeHtml(state.activeTag) + "\"");
    banner.classList.remove("hidden");
    banner.innerHTML =
      "<span>Showing <strong>" + matchedUnits.length + "</strong> matching story unit(s) across the trip for " +
      parts.join(" + ") + ".</span>" +
      (state.chapter !== "all" && TRIP.days.length > 1
        ? "<button type='button' class='action-btn' id='jump-all-matches'>View All Matching Days</button>"
        : "");
    let jumpBtn = document.getElementById("jump-all-matches");
    if (jumpBtn) {
      jumpBtn.addEventListener("click", function () {
        navigateToHash("#all");
      });
    }
  }

  // Story Content Builders
  /** Copy `text` to the system clipboard (with `execCommand` fallback) and flash confirmation. */
  function copyTextToClipboard(text, btnEl, defaultLabel) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        if (btnEl) {
          btnEl.textContent = "Copied!";
          setTimeout(function () { btnEl.textContent = defaultLabel; }, 1400);
        }
      });
    } else {
      let ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      if (btnEl) {
        btnEl.textContent = "Copied!";
        setTimeout(function () { btnEl.textContent = defaultLabel; }, 1400);
      }
    }
  }

  /** Open a standalone map card image inside the full-screen lightbox modal. */
  function openSingleImageModal(src, title, subtitle) {
    state.lightboxItems = [{
      unit_id: title,
      index: 1,
      total: 1,
      filename: subtitle || "",
      kind: "photo",
      full: src,
      caption: subtitle || "",
      telemetry: title,
      lat: null,
      lon: null
    }];
    state.lightboxIdx = 0;
    renderLightboxFrame();
  }

  /** Render the Trip Overview chapter (hero stats, narrative, telemetry rollups, day cards). */
  function buildOverviewView(container) {
    let stats = TRIP.stats || {};
    let hero = document.createElement("article");
    hero.className = "hero-card";

    let eleRange = (stats.min_ele_ft != null && stats.max_ele_ft != null)
      ? Math.round(stats.min_ele_ft).toLocaleString() + " – " + Math.round(stats.max_ele_ft).toLocaleString() + " ft"
      : "—";

    hero.innerHTML =
      "<div class='eyebrow'>Trip Overview · " + escapeHtml(TRIP.date_span || "") + "</div>" +
      "<h1 class='hero-title'>" + escapeHtml(TRIP.title || TRIP.trip_slug) + "</h1>" +
      (TRIP.tags && TRIP.tags.length
        ? "<div class='telemetry-pills'>" + TRIP.tags.slice(0, 10).map(function (t) {
            return "<span class='tel-pill'>" + escapeHtml(formatHashtagLabel(t)) + "</span>";
          }).join("") + "</div>"
        : "") +
      "<div class='stats-grid'>" +
        "<div class='stat-tile'><div class='stat-label'>Days</div><div class='stat-value'>" + (stats.days || TRIP.days.length) + "</div></div>" +
        "<div class='stat-tile'><div class='stat-label'>Distance</div><div class='stat-value'>" + (stats.total_mi != null ? stats.total_mi.toFixed(2) + " mi" : "—") + "</div></div>" +
        "<div class='stat-tile'><div class='stat-label'>Climb / Descent</div><div class='stat-value'>+" + Math.round(stats.total_gain_ft || 0).toLocaleString() + " / -" + Math.round(stats.total_loss_ft || 0).toLocaleString() + " ft</div></div>" +
        "<div class='stat-tile'><div class='stat-label'>Elevation Band</div><div class='stat-value'>" + eleRange + "</div></div>" +
        "<div class='stat-tile'><div class='stat-label'>Story Units</div><div class='stat-value'>" + (stats.total_units || allUnits.length) + "</div></div>" +
        "<div class='stat-tile'><div class='stat-label'>Photos &amp; Clips</div><div class='stat-value'>" + (stats.total_media || 0) + "</div></div>" +
      "</div>";
    container.appendChild(hero);

    if (TRIP.intro) {
      let introCard = document.createElement("article");
      introCard.className = "prose-card";
      introCard.innerHTML =
        "<div class='eyebrow'>Introduction</div>" +
        "<div class='story-prose'>" + renderMarkdownBlocks(TRIP.intro) + "</div>";
      container.appendChild(introCard);
    }

    let dirWrap = document.createElement("section");
    dirWrap.innerHTML = "<div class='eyebrow' style='margin:4px 0 10px 4px'>Day-by-Day Chapters</div>";
    let dirGrid = document.createElement("div");
    dirGrid.className = "day-directory";

    TRIP.days.forEach(function (d) {
      let card = document.createElement("div");
      card.className = "day-dir-card";
      let wBadge = d.weather_summary ? " · " + d.weather_summary : "";
      card.innerHTML =
        "<div>" +
          "<div class='eyebrow' style='color:" + d._color + "'>Day " + d.day_num + " · " + escapeHtml(d.date) + "</div>" +
          "<h3 class='unit-title'>" + escapeHtml(d.title || d.route_title) + "</h3>" +
          "<div class='location-line'>" +
            escapeHtml(d.distance_mi != null ? d.distance_mi.toFixed(2) + " mi" : "") +
            " · +" + Math.round(d.gain_ft || 0).toLocaleString() + " / -" + Math.round(d.loss_ft || 0).toLocaleString() + " ft" +
            " · " + (d.units ? d.units.length : 0) + " units" + escapeHtml(wBadge) +
          "</div>" +
        "</div>" +
        (d.overview_map
          ? "<img class='day-dir-thumb' loading='lazy' decoding='async' src='" + escapeHtml(safeAssetUrl(d.overview_map)) + "' alt='" + escapeHtml(d.day_id) + " map'>"
          : "<div>→</div>");
      card.addEventListener("click", function () {
        navigateToHash("#" + d.day_id);
      });
      dirGrid.appendChild(card);
    });
    dirWrap.appendChild(dirGrid);
    container.appendChild(dirWrap);

    if (Array.isArray(TRIP.trip_notes) && TRIP.trip_notes.length) {
      let notesCard = document.createElement("article");
      notesCard.className = "prose-card";
      notesCard.innerHTML =
        "<div class='eyebrow'>Trip Field Notes</div>" +
        "<div class='notes-box'><ul>" +
        TRIP.trip_notes.map(function (n) { return "<li>" + formatInlineMarkdown(n) + "</li>"; }).join("") +
        "</ul></div>";
      container.appendChild(notesCard);
    }

    if (TRIP.outro) {
      let outroCard = document.createElement("article");
      outroCard.className = "prose-card";
      outroCard.innerHTML =
        "<div class='eyebrow'>Reflections &amp; Epilogue</div>" +
        "<div class='story-prose'>" + renderMarkdownBlocks(TRIP.outro) + "</div>";
      container.appendChild(outroCard);
    }
  }

  /** Build a Day chapter header card with route stats, weather/bio/energy pills, and summary. */
  function buildDayHeaderCard(day) {
    let card = document.createElement("article");
    card.className = "day-header-card";
    card.id = "chapter-" + day.day_id;

    let pills = [];
    if (day.distance_mi != null) pills.push("<span class='tel-pill'>" + day.distance_mi.toFixed(2) + " mi</span>");
    if (day.ele_range_label) pills.push("<span class='tel-pill'>" + escapeHtml(day.ele_range_label) + "</span>");
    if (day.gain_ft != null) {
      pills.push("<span class='tel-pill'>+" + Math.round(day.gain_ft).toLocaleString() + " / -" + Math.round(day.loss_ft || 0).toLocaleString() + " ft</span>");
    }
    if (day.active_window) pills.push("<span class='tel-pill'>" + escapeHtml(day.active_window) + "</span>");
    if (day.weather_summary) pills.push("<span class='tel-pill weather-pill'>🌡 " + escapeHtml(day.weather_summary) + "</span>");
    if (day.night_summary) pills.push("<span class='tel-pill weather-pill'>⛺ " + escapeHtml(day.night_summary) + "</span>");
    if (day.biometrics_summary) pills.push("<span class='tel-pill bio-pill'>👣 " + escapeHtml(day.biometrics_summary) + "</span>");
    if (day.energy_summary) pills.push("<span class='tel-pill energy-pill'>⚡ " + escapeHtml(day.energy_summary) + "</span>");

    let mapBtnHtml = day.overview_map
      ? "<button type='button' class='action-btn day-ov-map-btn'>Topo Overview Card</button>"
      : "";

    card.innerHTML =
      "<div class='card-toolbar'>" +
        "<div class='eyebrow' style='color:" + day._color + ";margin-bottom:0'>Day " + day.day_num + " · " + escapeHtml(day.date) + "</div>" +
        "<div class='card-actions'>" +
          "<button type='button' class='action-btn day-focus-btn'>Fit Day Route</button>" +
          mapBtnHtml +
        "</div>" +
      "</div>" +
      "<h2 class='day-title'>" + escapeHtml(day.title || day.route_title) + "</h2>" +
      (day.title && day.route_title && day.title !== day.route_title
        ? "<div class='location-line'>" + escapeHtml(day.route_title) + "</div>"
        : "") +
      "<div class='telemetry-pills'>" + pills.join("") + "</div>" +
      (day.summary ? "<div class='story-prose'>" + renderMarkdownBlocks(day.summary) + "</div>" : "") +
      (Array.isArray(day.day_notes) && day.day_notes.length
        ? "<div class='notes-box'><div class='notes-box-title'>Day Field Notes</div><ul>" +
          day.day_notes.map(function (n) { return "<li>" + formatInlineMarkdown(n) + "</li>"; }).join("") +
          "</ul></div>"
        : "");

    let focusBtn = card.querySelector(".day-focus-btn");
    focusBtn.addEventListener("click", function () {
      if (isMobileViewport()) {
        setMobilePane("map");
      }
      state.activeUnitId = null;
      document.querySelectorAll(".unit-card.active-unit").forEach(function (el) { el.classList.remove("active-unit"); });
      renderMapForState(false);
      let coords = (day.track || []).map(function (p) { return [p[0], p[1]]; });
      if (coords.length) map.flyToBounds(coords, { padding: [42, 42], maxZoom: 16.5 });
    });

    let ovBtn = card.querySelector(".day-ov-map-btn");
    if (ovBtn && day.overview_map) {
      ovBtn.addEventListener("click", function () {
        openSingleImageModal(day.overview_map, day.day_id + " Overview Map", day.title || day.route_title);
      });
    }
    return card;
  }

  /** Build a Story Unit card with prose, tags, `?social=1` controls, telemetry, and photo grid. */
  function buildUnitCard(unit) {
    let card = document.createElement("article");
    card.className = "unit-card";
    if (isSocialMode && isUnitPosted(unit.unit_id)) card.classList.add("is-posted");
    if (state.activeUnitId && state.activeUnitId.toLowerCase() === unit.unit_id.toLowerCase()) {
      card.classList.add("active-unit");
    }
    card.id = "unit-" + unit.unit_id;
    card.dataset.unitId = unit.unit_id;

    let pills = [];
    if (unit.trail_mile) pills.push("<span class='tel-pill'>mi " + escapeHtml(unit.trail_mile.replace(/^mi\s+/i, "")) + "</span>");
    if (unit.elevation_ft) pills.push("<span class='tel-pill'>" + escapeHtml(unit.elevation_ft) + "</span>");
    if (unit.time) pills.push("<span class='tel-pill'>" + escapeHtml(unit.time) + "</span>");

    let mapBtnHtml = unit.unit_map
      ? "<button type='button' class='action-btn unit-map-card-btn'>Topo Map Card</button>"
      : "";

    let socialHtml = "";
    if (isSocialMode) {
      let storyLen = (unit.story || "").length;
      let cap = (TRIP.settings && TRIP.settings.instagram_max_chars) || 2200;
      let charCls = "char-badge" + (storyLen > cap ? " over" : (storyLen > cap * 0.9 ? " warn" : ""));
      let posted = isUnitPosted(unit.unit_id);
      socialHtml =
        "<div class='social-unit-bar'>" +
          "<div style='display:flex;align-items:center;gap:8px;flex-wrap:wrap'>" +
            "<span class='" + charCls + "'>" + storyLen.toLocaleString() + " / " + cap.toLocaleString() + " chars</span>" +
            "<span style='color:var(--text-muted)'><code>" + escapeHtml(unit.source_folder || unit.unit_id) + "</code></span>" +
          "</div>" +
          "<div style='display:flex;align-items:center;gap:6px;flex-wrap:wrap'>" +
            "<button type='button' class='action-btn social-copy-story'>Copy ## Story</button>" +
            "<button type='button' class='action-btn social-copy-tags'>Copy + #Tags</button>" +
            "<label class='action-btn' style='cursor:pointer'>" +
              "<input type='checkbox' class='social-posted-cb' " + (posted ? "checked" : "") + "> Posted" +
            "</label>" +
          "</div>" +
        "</div>";
    }

    card.innerHTML =
      "<div class='card-toolbar'>" +
        "<div class='eyebrow' style='margin-bottom:0'>" + escapeHtml(unit.unit_id) + " · " + escapeHtml(unit.date || "") + "</div>" +
        "<div class='card-actions'>" +
          "<button type='button' class='action-btn unit-focus-btn'>Focus on Map</button>" +
          mapBtnHtml +
        "</div>" +
      "</div>" +
      "<h3 class='unit-title'>" + escapeHtml(unit.title || unit.unit_id) + "</h3>" +
      (unit.location ? "<div class='location-line'>" + escapeHtml(unit.location) + "</div>" : "") +
      "<div class='telemetry-pills'>" + pills.join("") + "</div>" +
      socialHtml +
      (unit.story ? "<div class='story-prose'>" + renderMarkdownBlocks(unit.story) + "</div>" : "") +
      (Array.isArray(unit.notes) && unit.notes.length
        ? "<div class='notes-box'><div class='notes-box-title'>Unit Field Notes</div><ul>" +
          unit.notes.map(function (n) { return "<li>" + formatInlineMarkdown(n) + "</li>"; }).join("") +
          "</ul></div>"
        : "") +
      "<div class='media-grid'></div>" +
      (Array.isArray(unit.tags) && unit.tags.length
        ? "<div class='unit-tags'>" + unit.tags.map(function (t) {
            let lbl = formatHashtagLabel(t);
            return lbl
              ? "<button type='button' class='unit-tag' data-tag='" + escapeHtml(t) + "'>" + escapeHtml(lbl) + "</button>"
              : "";
          }).join("") + "</div>"
        : "");

    let focusBtn = card.querySelector(".unit-focus-btn");
    focusBtn.addEventListener("click", function () {
      if (isMobileViewport()) {
        setMobilePane("map");
      }
      setActiveUnit(unit.unit_id, "unit");
    });

    let mapCardBtn = card.querySelector(".unit-map-card-btn");
    if (mapCardBtn && unit.unit_map) {
      mapCardBtn.addEventListener("click", function () {
        openSingleImageModal(unit.unit_map, unit.unit_id + " Topo Map Card", unit.title || unit.unit_id);
      });
    }

    if (isSocialMode) {
      let btnCopyStory = card.querySelector(".social-copy-story");
      btnCopyStory.addEventListener("click", function () {
        copyTextToClipboard(unit.story || "", btnCopyStory, "Copy ## Story");
      });
      let btnCopyTags = card.querySelector(".social-copy-tags");
      btnCopyTags.addEventListener("click", function () {
        let hashTags = (unit.tags || []).map(function (t) {
          let tok = String(t == null ? "" : t).trim().replace(/^#+/, "").replace(/[^A-Za-z0-9_\u00C0-\u024F]+/g, "");
          return tok ? "#" + tok : "";
        }).filter(Boolean).join(" ");
        let payload = (unit.story || "") + (hashTags ? "\n\n" + hashTags : "");
        copyTextToClipboard(payload.trim(), btnCopyTags, "Copy + #Tags");
      });
      let cbPosted = card.querySelector(".social-posted-cb");
      cbPosted.addEventListener("change", function () {
        setUnitPosted(unit.unit_id, cbPosted.checked);
        card.classList.toggle("is-posted", cbPosted.checked);
        syncFilterButtons();
        if (state.hidePosted && cbPosted.checked) renderAll(false);
      });
    }

    card.querySelectorAll(".unit-tag").forEach(function (tagEl) {
      tagEl.addEventListener("click", function () {
        let tg = tagEl.getAttribute("data-tag");
        state.activeTag = state.activeTag === tg ? null : tg;
        renderAll(false);
      });
    });

    let grid = card.querySelector(".media-grid");
    let visMedia = visibleMediaForUnit(unit);
    if (!visMedia.length) {
      grid.classList.add("hidden");
    } else {
      visMedia.forEach(function (m) {
        let tile = document.createElement("button");
        tile.type = "button";
        tile.className = "media-tile";
        let thumbSrc = m.thumb || m.poster || m.full;
        let kindBadge = "";
        if (m.kind === "video") {
          kindBadge = "<span class='tile-badge-kind'>▶ VIDEO</span>";
        } else if (m.is_gps_status) {
          kindBadge = "<span class='tile-badge-kind gps-kind'>GPS</span>";
        }
        tile.innerHTML =
          (thumbSrc ? "<img loading='lazy' decoding='async' src='" + escapeHtml(safeAssetUrl(thumbSrc)) + "' alt='" + escapeHtml(m.filename) + "'>" : "") +
          "<span class='tile-badge-num'>#" + String(m.index).padStart(2, "0") + "</span>" +
          kindBadge +
          (m.caption ? "<div class='tile-caption-overlay'>" + escapeHtml(m.caption) + "</div>" : "");

        tile.addEventListener("mouseenter", function () {
          highlightMediaOnMap(unit.unit_id, m.filename || m.index, true);
        });
        tile.addEventListener("mouseleave", function () {
          highlightMediaOnMap(unit.unit_id, m.filename || m.index, false);
        });
        tile.addEventListener("click", function () {
          openLightboxForUnitItem(unit, m);
        });
        grid.appendChild(tile);
      });
    }
    return card;
  }

  /** Attach an `IntersectionObserver` syncing the active Story Unit card while scrolling. */
  function attachScrollObserver() {
    if (state.unitObserver) {
      state.unitObserver.disconnect();
      state.unitObserver = null;
    }
    if (typeof IntersectionObserver === "undefined") return;
    let root = document.getElementById("story-pane");
    state.unitObserver = new IntersectionObserver(function (entries) {
      let best = null;
      entries.forEach(function (ent) {
        if (ent.isIntersecting) {
          if (!best || ent.intersectionRatio > best.intersectionRatio) best = ent;
        }
      });
      if (best && best.target && best.target.dataset.unitId) {
        let uid = best.target.dataset.unitId;
        if (state.activeUnitId !== uid) {
          setActiveUnit(uid, state.chapter === "all" ? "unit" : false);
        }
      }
    }, {
      root: root,
      rootMargin: "-18% 0px -55% 0px",
      threshold: [0.15, 0.4, 0.7]
    });

    document.querySelectorAll(".unit-card").forEach(function (el) {
      state.unitObserver.observe(el);
    });
  }

  /** Set `state.activeUnitId`, highlight its DOM card, and update map focus. */
  function setActiveUnit(unitId, flyMode) {
    state.activeUnitId = unitId;
    document.querySelectorAll(".unit-card").forEach(function (el) {
      el.classList.toggle("active-unit", el.dataset.unitId === unitId);
    });
    renderMapForState(flyMode);
  }

  /** Scroll smoothly to `unitId` in the story pane and optionally fly the map to its bounds. */
  function scrollToUnitCard(unitId, focusMap) {
    let el = document.getElementById("unit-" + unitId);
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "start" });
      setActiveUnit(unitId, focusMap ? "unit" : false);
    }
  }

  /** Render the complete Story Pane DOM for `overview`, `all`, or a single `DayNN` chapter. */
  function renderStoryPane() {
    let container = document.getElementById("story-content");
    container.innerHTML = "";

    if (state.chapter === "overview") {
      buildOverviewView(container);
      return;
    }

    let days = state.chapter === "all"
      ? TRIP.days
      : [dayById.get(state.chapter.toLowerCase())].filter(Boolean);

    days.forEach(function (day) {
      container.appendChild(buildDayHeaderCard(day));
      let matched = (day.units || []).filter(unitMatchesFilters);
      if (!matched.length) {
        let empty = document.createElement("div");
        empty.className = "prose-card";
        empty.innerHTML = "<p style='color:var(--text-muted);margin:0'>No story units match the current filter in " + escapeHtml(day.day_id) + ".</p>";
        container.appendChild(empty);
      } else {
        matched.forEach(function (u) {
          container.appendChild(buildUnitCard(u));
        });
      }
    });

    if (days.length === 1 && TRIP.days.length > 1) {
      let curDay = days[0];
      let idx = TRIP.days.indexOf(curDay);
      let pager = document.createElement("div");
      pager.className = "pager-row";
      let prevBtn = document.createElement("button");
      prevBtn.type = "button";
      prevBtn.className = "action-btn";
      if (idx > 0) {
        let pd = TRIP.days[idx - 1];
        prevBtn.textContent = "← Day " + pd.day_num + ": " + (pd.title || pd.route_title);
        prevBtn.addEventListener("click", function () { navigateToHash("#" + pd.day_id); });
      } else {
        prevBtn.textContent = "← Trip Overview";
        prevBtn.addEventListener("click", function () { navigateToHash("#overview"); });
      }
      pager.appendChild(prevBtn);

      if (idx + 1 < TRIP.days.length) {
        let nd = TRIP.days[idx + 1];
        let nextBtn = document.createElement("button");
        nextBtn.type = "button";
        nextBtn.className = "action-btn";
        nextBtn.textContent = "Day " + nd.day_num + ": " + (nd.title || nd.route_title) + " →";
        nextBtn.addEventListener("click", function () { navigateToHash("#" + nd.day_id); });
        pager.appendChild(nextBtn);
      }
      container.appendChild(pager);
    }

    attachScrollObserver();
  }

  // Lightbox Controller
  let lbEl = document.getElementById("lightbox");
  let lbMediaWrap = document.getElementById("lb-media-wrap");

  /** Open the full-screen media lightbox positioned at `(unit, mediaItem)`. */
  function openLightboxForUnitItem(unit, mediaItem) {
    let list = [];
    let unitsScope = state.chapter === "all"
      ? allUnits.filter(unitMatchesFilters)
      : (unit._day.units || []).filter(unitMatchesFilters);

    unitsScope.forEach(function (u) {
      let vis = visibleMediaForUnit(u);
      vis.forEach(function (m) {
        let telBits = [];
        if (m.time_local) telBits.push(m.time_local + " " + (TRIP.tz_label || ""));
        if (m.cum_mi != null) telBits.push("mi " + m.cum_mi.toFixed(2));
        if (m.ele_ft != null) telBits.push(Math.round(m.ele_ft).toLocaleString() + " ft");
        if (m.bearing_deg != null) telBits.push("Bearing " + Math.round(m.bearing_deg) + "°");
        list.push({
          unit_id: u.unit_id,
          index: m.index,
          total: (u.media || []).length,
          filename: m.filename,
          kind: m.kind,
          full: m.full,
          poster: m.poster || m.thumb,
          caption: m.caption || "",
          telemetry: telBits.join("  ·  "),
          lat: m.lat,
          lon: m.lon
        });
      });
    });

    let foundIdx = list.findIndex(function (x) {
      if (x.unit_id !== unit.unit_id) return false;
      if (mediaItem.filename && x.filename) return x.filename === mediaItem.filename;
      return x.index === mediaItem.index;
    });
    if (foundIdx === -1) return;
    state.lightboxItems = list;
    state.lightboxIdx = foundIdx;
    renderLightboxFrame();
  }

  /** Render the current lightbox photo/video stage, EXIF/route telemetry bar, and caption. */
  function renderLightboxFrame() {
    if (state.lightboxIdx < 0 || state.lightboxIdx >= state.lightboxItems.length) {
      closeLightbox();
      return;
    }
    let item = state.lightboxItems[state.lightboxIdx];
    lbEl.classList.remove("hidden");
    document.getElementById("lb-unit").textContent = item.unit_id;
    document.getElementById("lb-index").textContent = "#" + String(item.index).padStart(2, "0");
    document.getElementById("lb-filename").textContent = item.filename;
    document.getElementById("lb-telemetry").textContent = item.telemetry || "";
    document.getElementById("lb-caption").textContent = item.caption || "";
    document.getElementById("lb-locate-btn").classList.toggle("hidden", !Number.isFinite(item.lat));

    lbMediaWrap.innerHTML = "";
    if (item.kind === "video") {
      let vid = document.createElement("video");
      vid.controls = true;
      vid.playsInline = true;
      vid.preload = "metadata";
      if (item.poster) vid.poster = safeAssetUrl(item.poster);
      vid.src = safeAssetUrl(item.full);
      lbMediaWrap.appendChild(vid);
    } else {
      let img = document.createElement("img");
      img.src = safeAssetUrl(item.full);
      img.alt = item.caption || item.filename;
      lbMediaWrap.appendChild(img);
    }
  }

  /** Close the media lightbox and pause any active `<video>` playback. */
  function closeLightbox() {
    lbEl.classList.add("hidden");
    lbMediaWrap.innerHTML = "";
    state.lightboxIdx = -1;
  }

  /** Advance or rewind the open media lightbox by `delta` items with wrap-around. */
  function stepLightbox(delta) {
    if (!state.lightboxItems.length) return;
    state.lightboxIdx = (state.lightboxIdx + delta + state.lightboxItems.length) % state.lightboxItems.length;
    renderLightboxFrame();
  }

  document.getElementById("lb-close").addEventListener("click", closeLightbox);
  document.getElementById("lb-backdrop").addEventListener("click", closeLightbox);
  document.getElementById("lb-prev").addEventListener("click", function () { stepLightbox(-1); });
  document.getElementById("lb-next").addEventListener("click", function () { stepLightbox(1); });
  document.getElementById("lb-copy-btn").addEventListener("click", function () {
    let item = state.lightboxItems[state.lightboxIdx];
    if (item) copyTextToClipboard(item.caption || item.filename, document.getElementById("lb-copy-btn"), "Copy Caption");
  });
  document.getElementById("lb-locate-btn").addEventListener("click", function () {
    let item = state.lightboxItems[state.lightboxIdx];
    if (item && Number.isFinite(item.lat)) {
      closeLightbox();
      if (isMobileViewport()) {
        setMobilePane("map");
      }
      let uidKey = String(item.unit_id || "").toLowerCase();
      if (unitById.has(uidKey)) {
        setActiveUnit(item.unit_id, false);
      }
      map.setView([item.lat, item.lon], 17.5);
      highlightMediaOnMap(item.unit_id, item.filename || item.index, true);
    }
  });

  let lbStageEl = document.getElementById("lb-stage");
  let lbSwipe = { active: false, x0: 0, y0: 0, t0: 0 };
  if (lbStageEl) {
    lbStageEl.addEventListener("touchstart", function (e) {
      if (!e.touches || e.touches.length !== 1 || (e.target && e.target.tagName === "VIDEO")) {
        lbSwipe.active = false;
        return;
      }
      lbSwipe.active = true;
      lbSwipe.x0 = e.touches[0].clientX;
      lbSwipe.y0 = e.touches[0].clientY;
      lbSwipe.t0 = Date.now();
    }, { passive: true });
    lbStageEl.addEventListener("touchmove", function (e) {
      if (e.touches && e.touches.length > 1) {
        lbSwipe.active = false;
      }
    }, { passive: true });
    lbStageEl.addEventListener("touchend", function (e) {
      if (!lbSwipe.active || !e.changedTouches || e.changedTouches.length !== 1) return;
      lbSwipe.active = false;
      let dx = e.changedTouches[0].clientX - lbSwipe.x0;
      let dy = e.changedTouches[0].clientY - lbSwipe.y0;
      let dt = Date.now() - lbSwipe.t0;
      if (dt <= 850 && Math.abs(dx) >= 44 && Math.abs(dx) > Math.abs(dy) * 1.35) {
        stepLightbox(dx < 0 ? 1 : -1);
      }
    }, { passive: true });
  }

  // Keyboard Shortcuts
  window.addEventListener("keydown", function (e) {
    if (!lbEl.classList.contains("hidden")) {
      if (e.key === "Escape") closeLightbox();
      else if (e.key === "ArrowLeft") stepLightbox(-1);
      else if (e.key === "ArrowRight") stepLightbox(1);
      else if (e.key === "c" || e.key === "C") document.getElementById("lb-copy-btn").click();
      else if (e.key === "m" || e.key === "M") document.getElementById("lb-locate-btn").click();
      return;
    }
    if (e.key === "/" && document.activeElement !== document.getElementById("search-input")) {
      e.preventDefault();
      document.getElementById("search-input").focus();
    }
  });

  // UI Event Wiring
  const searchInput = document.getElementById("search-input");
  const searchClear = document.getElementById("search-clear");
  let searchDebounceTimer = null;
  searchInput.addEventListener("input", function () {
    state.searchQuery = searchInput.value;
    searchClear.classList.toggle("hidden", !state.searchQuery);
    if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
    searchDebounceTimer = setTimeout(function () {
      searchDebounceTimer = null;
      renderAll(false);
    }, 120);
  });
  searchClear.addEventListener("click", function () {
    if (searchDebounceTimer) {
      clearTimeout(searchDebounceTimer);
      searchDebounceTimer = null;
    }
    searchInput.value = "";
    state.searchQuery = "";
    searchClear.classList.add("hidden");
    renderAll(false);
  });

  document.getElementById("tags-toggle").addEventListener("click", function () {
    let drawer = document.getElementById("tag-drawer");
    let hidden = drawer.classList.toggle("hidden");
    this.setAttribute("aria-expanded", hidden ? "false" : "true");
  });

  gpsToggleBtn.addEventListener("click", function () {
    state.showGpsStatus = !state.showGpsStatus;
    renderAll(false);
  });

  document.getElementById("theme-toggle").addEventListener("click", function () {
    let html = document.documentElement;
    let next = html.getAttribute("data-theme") === "light" ? "dark" : "light";
    html.setAttribute("data-theme", next);
    this.textContent = next === "light" ? "☾" : "☀";
    renderElevationProfile(null);
  });

  let hidePostedCb = document.getElementById("social-hide-posted");
  if (hidePostedCb) {
    hidePostedCb.addEventListener("change", function () {
      state.hidePosted = hidePostedCb.checked;
      renderAll(false);
    });
  }

  let mobFilterToggle = document.getElementById("mobile-filter-toggle");
  if (mobFilterToggle) {
    mobFilterToggle.addEventListener("click", function () {
      state.mobileFiltersOpen = !state.mobileFiltersOpen;
      document.getElementById("topbar").classList.toggle("mobile-filters-open", state.mobileFiltersOpen);
      syncFilterButtons();
    });
  }

  document.querySelectorAll(".mob-btn").forEach(function (btn) {
    btn.addEventListener("click", function () {
      setMobilePane(btn.getAttribute("data-pane") || "story");
    });
  });

  // Hash Router (#overview, #all, #Day03, #Day03_05, #Day03_05/12)
  /** Push or apply URL hash route `hash` (`#overview`, `#all`, `#Day01`, `#Day01_02/3`). */
  function navigateToHash(hash) {
    if (window.location.hash === hash) {
      applyHashRoute(true);
    } else {
      window.location.hash = hash;
    }
  }

  /** Parse `window.location.hash` and synchronize chapter, active unit, map, and lightbox. */
  function applyHashRoute(flyMap) {
    let raw = (window.location.hash || "").replace(/^#/, "").trim();
    if (!raw) {
      raw = (TRIP.days.length === 1 && !TRIP.intro && !TRIP.outro) ? TRIP.days[0].day_id : "overview";
    }
    let parts = raw.split("/");
    let target = parts[0];
    let mediaNum = parts[1] ? parseInt(parts[1], 10) : null;

    let low = target.toLowerCase();
    let targetUnit = unitById.get(low);
    let targetDay = dayById.get(low);

    if (low === "overview") {
      state.chapter = "overview";
      state.activeUnitId = null;
      renderAll(flyMap ? "chapter" : false);
      document.getElementById("story-pane").scrollTop = 0;
    } else if (low === "all") {
      state.chapter = "all";
      state.activeUnitId = null;
      renderAll(flyMap ? "chapter" : false);
      document.getElementById("story-pane").scrollTop = 0;
    } else if (targetDay) {
      state.chapter = targetDay.day_id;
      state.activeUnitId = null;
      renderAll(flyMap ? "chapter" : false);
      document.getElementById("story-pane").scrollTop = 0;
    } else if (targetUnit) {
      let mItem = mediaNum != null
        ? (targetUnit.media || []).find(function (m) { return m.index === mediaNum; })
        : null;
      if (mItem && mItem.is_gps_status && !state.showGpsStatus) {
        state.showGpsStatus = true;
      }
      state.chapter = targetUnit._day.day_id;
      state.activeUnitId = targetUnit.unit_id;
      renderAll(false);
      scrollToUnitCard(targetUnit.unit_id, true);
      if (mItem) openLightboxForUnitItem(targetUnit, mItem);
    } else {
      state.chapter = "overview";
      state.activeUnitId = null;
      renderAll(flyMap ? "chapter" : false);
    }
  }

  /** Re-render chapter tabs, filter banners, story pane, and map layers for `flyMode`. */
  function renderAll(flyMode) {
    syncFilterButtons();
    renderChapterTabs();
    renderTagDrawer();
    renderSearchBanner();
    renderStoryPane();
    renderMapForState(flyMode);
  }

  window.addEventListener("hashchange", function () {
    applyHashRoute(true);
  });

  applyHashRoute(true);
  requestAnimationFrame(function () {
    map.invalidateSize();
    if (state.activeBounds && state.activeBounds.isValid()) {
      map.fitBounds(state.activeBounds, { padding: [42, 42], maxZoom: 16.5 });
    }
    renderElevationProfile(null);
  });
})();
