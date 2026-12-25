/**
 * cairn-log :: First-Party 2D Web Mercator Slippy Map Engine (`cairn_map.js`)
 * Self-contained EPSG:3857 tile, SVG polyline/wedge, HTML pin, and Offline.Grid renderer
 * compatible with both `file://` archives and `https://` static hosts.
 */
(function (global) {
  "use strict";

  const TILE_SIZE = 256;
  const MAX_LAT = 85.05112878;
  const EARTH_R = 6378137.0;
  const SVG_NS = "http://www.w3.org/2000/svg";

  /** Clamp numeric value `v` to the closed interval `[lo, hi]`. */
  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  /** Wrap longitude `lng` in degrees into the canonical `[-180, 180]` interval. */
  function wrapLng(lng) {
    let w = ((lng + 180.0) % 360.0 + 360.0) % 360.0 - 180.0;
    return w === -180.0 && lng > 0 ? 180.0 : w;
  }

  /** Project WGS84 `(lat, lng)` in degrees to EPSG:3857 world pixel coordinates at `zoom`. */
  function latLngToWorld(lat, lng, zoom) {
    let scale = TILE_SIZE * Math.pow(2, zoom);
    let cLat = clamp(lat, -MAX_LAT, MAX_LAT);
    let x = ((lng + 180.0) / 360.0) * scale;
    let sinLat = Math.sin((cLat * Math.PI) / 180.0);
    let y = (0.5 - Math.log((1.0 + sinLat) / (1.0 - sinLat)) / (4.0 * Math.PI)) * scale;
    return { x: x, y: y };
  }

  /** Unproject EPSG:3857 world pixel `(wx, wy)` at `zoom` back to WGS84 `{lat, lng}`. */
  function worldToLatLng(wx, wy, zoom) {
    let scale = TILE_SIZE * Math.pow(2, zoom);
    let lng = (wx / scale) * 360.0 - 180.0;
    let n = Math.PI - (2.0 * Math.PI * wy) / scale;
    let lat = (180.0 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
    return { lat: clamp(lat, -MAX_LAT, MAX_LAT), lng: lng };
  }

  /** Construct an extensible geographic bounding box over optional `[lat, lng]` points. */
  function LatLngBounds(points) {
    this.minLat = Infinity;
    this.maxLat = -Infinity;
    this.minLng = Infinity;
    this.maxLng = -Infinity;
    if (Array.isArray(points)) {
      for (let i = 0; i < points.length; i++) {
        this.extend(points[i]);
      }
    }
  }
  /** Expand this bounding box in place to include `pt` (`[lat, lng]` or `{lat, lng}`). */
  LatLngBounds.prototype.extend = function (pt) {
    if (!pt) return this;
    let lat = Array.isArray(pt) ? pt[0] : pt.lat;
    let lng = Array.isArray(pt) ? pt[1] : pt.lng;
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return this;
    if (lat < this.minLat) this.minLat = lat;
    if (lat > this.maxLat) this.maxLat = lat;
    if (lng < this.minLng) this.minLng = lng;
    if (lng > this.maxLng) this.maxLng = lng;
    return this;
  };
  /** Return `true` when at least one finite coordinate has been added. */
  LatLngBounds.prototype.isValid = function () {
    return Number.isFinite(this.minLat) && Number.isFinite(this.minLng);
  };
  /** Return the geographic midpoint `{lat, lng}` of this bounding box. */
  LatLngBounds.prototype.getCenter = function () {
    return {
      lat: 0.5 * (this.minLat + this.maxLat),
      lng: 0.5 * (this.minLng + this.maxLng)
    };
  };

  /** Construct an XYZ slippy raster tile layer (with `maxNativeZoom` overzooming) or `Offline.Grid` canvas. */
  function TileLayer(urlTemplate, options) {
    this.urlTemplate = urlTemplate;
    this.options = Object.assign({
      minZoom: 2,
      maxZoom: 19,
      maxNativeZoom: 18,
      attribution: "",
      opacity: 1.0,
      zIndex: 1,
      isGrid: false
    }, options || {});
    this._map = null;
    this._container = null;
    this._tiles = new Map();
    this._canvas = null;
  }

  /** Attach this tile layer to `map` and return `this`. */
  TileLayer.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };

  /** Create the DOM pane container (and graticule `<canvas>` when `isGrid` is enabled). */
  TileLayer.prototype._onAdd = function (map) {
    this._map = map;
    let el = document.createElement("div");
    el.className = "cairn-map-pane";
    el.style.zIndex = String(100 + (this.options.zIndex || 1));
    el.style.opacity = String(this.options.opacity);
    if (this.options.isGrid) {
      let cv = document.createElement("canvas");
      cv.className = "cairn-map-grid-canvas";
      el.appendChild(cv);
      this._canvas = cv;
    }
    this._container = el;
    map._tilePane.appendChild(el);
    this._update();
  };

  /** Detach all active tile elements and release the DOM container. */
  TileLayer.prototype._onRemove = function () {
    if (this._container && this._container.parentNode) {
      this._container.parentNode.removeChild(this._container);
    }
    this._tiles.clear();
    this._container = null;
    this._canvas = null;
    this._map = null;
  };

  /** Render the zero-network WGS84 coordinate graticule fallback onto `<canvas>`. */
  TileLayer.prototype._renderGrid = function () {
    let map = this._map;
    let cv = this._canvas;
    if (!map || !cv) return;
    let w = map._width;
    let h = map._height;
    if (w <= 0 || h <= 0) return;
    let dpr = window.devicePixelRatio || 1;
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    let ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    let grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, "#101824");
    grad.addColorStop(1, "#162131");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, w, h);

    let tl = map.containerPointToLatLng(0, 0);
    let br = map.containerPointToLatLng(w, h);
    let spanDeg = Math.abs(br.lng - tl.lng);
    let steps = [0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 45.0, 90.0];
    let step = steps[steps.length - 1];
    for (let i = 0; i < steps.length; i++) {
      if (spanDeg / steps[i] <= 7) {
        step = steps[i];
        break;
      }
    }
    let prec = step >= 1.0 ? 0 : (step < 0.01 ? 3 : 2);

    ctx.strokeStyle = "rgba(148, 163, 184, 0.16)";
    ctx.lineWidth = 1;
    ctx.fillStyle = "rgba(148, 163, 184, 0.58)";
    ctx.font = "10px ui-monospace, SFMono-Regular, Consolas, monospace";

    let lngStart = Math.floor(Math.min(tl.lng, br.lng) / step) * step;
    let lngEnd = Math.ceil(Math.max(tl.lng, br.lng) / step) * step;
    for (let lng = lngStart; lng <= lngEnd + 1e-9; lng += step) {
      let ptX = map.latLngToContainerPoint(tl.lat, lng);
      ctx.beginPath();
      ctx.moveTo(Math.round(ptX.x) + 0.5, 0);
      ctx.lineTo(Math.round(ptX.x) + 0.5, h);
      ctx.stroke();
      ctx.fillText(wrapLng(lng).toFixed(prec) + "°", ptX.x + 4, 14);
    }

    let latStart = Math.floor(Math.min(tl.lat, br.lat) / step) * step;
    let latEnd = Math.ceil(Math.max(tl.lat, br.lat) / step) * step;
    for (let lat = latStart; lat <= latEnd + 1e-9; lat += step) {
      let ptY = map.latLngToContainerPoint(lat, tl.lng);
      ctx.beginPath();
      ctx.moveTo(0, Math.round(ptY.y) + 0.5);
      ctx.lineTo(w, Math.round(ptY.y) + 0.5);
      ctx.stroke();
      ctx.fillText(lat.toFixed(prec) + "°", 6, ptY.y - 4);
    }
  };

  /** Reconcile visible XYZ tile `<img>` nodes and CSS 3D transforms for the current viewport. */
  TileLayer.prototype._update = function () {
    let map = this._map;
    if (!map || !this._container) return;
    if (this.options.isGrid) {
      this._renderGrid();
      return;
    }
    let w = map._width;
    let h = map._height;
    if (w <= 0 || h <= 0) return;

    let z = map._zoom;
    let zInt = Math.max(this.options.minZoom, Math.min(this.options.maxZoom, Math.round(z)));
    let nativeZ = Math.min(zInt, this.options.maxNativeZoom || zInt);
    let scale = Math.pow(2, z - nativeZ);
    let tileSpanPx = TILE_SIZE * scale;
    let maxTileIdx = Math.pow(2, nativeZ);

    let centerWorld = latLngToWorld(map._center.lat, map._center.lng, nativeZ);
    let halfW = (w / 2.0) / scale;
    let halfH = (h / 2.0) / scale;

    let minWorldX = centerWorld.x - halfW;
    let maxWorldX = centerWorld.x + halfW;
    let minWorldY = centerWorld.y - halfH;
    let maxWorldY = centerWorld.y + halfH;

    let minTx = Math.floor(minWorldX / TILE_SIZE);
    let maxTx = Math.floor(maxWorldX / TILE_SIZE);
    let minTy = Math.max(0, Math.floor(minWorldY / TILE_SIZE));
    let maxTy = Math.min(maxTileIdx - 1, Math.floor(maxWorldY / TILE_SIZE));

    let activeKeys = new Set();
    for (let ty = minTy; ty <= maxTy; ty++) {
      for (let tx = minTx; tx <= maxTx; tx++) {
        let wrappedX = ((tx % maxTileIdx) + maxTileIdx) % maxTileIdx;
        let key = nativeZ + "/" + tx + "/" + ty;
        activeKeys.add(key);
        let img = this._tiles.get(key);
        if (!img) {
          img = document.createElement("img");
          img.className = "cairn-map-tile";
          img.alt = "";
          img.decoding = "async";
          img.referrerPolicy = "no-referrer-when-downgrade";
          let subs = this.options.subdomains || ["a", "b", "c"];
          let s = subs[Math.abs(tx + ty) % subs.length];
          let url = this.urlTemplate
            .replace("{s}", s)
            .replace("{z}", String(nativeZ))
            .replace("{x}", String(wrappedX))
            .replace("{y}", String(ty));
          (function (tileEl) {
            tileEl.onload = function () {
              tileEl.classList.add("cairn-map-tile-loaded");
            };
            tileEl.onerror = function () {
              tileEl.style.display = "none";
            };
          })(img);
          img.src = url;
          this._container.appendChild(img);
          this._tiles.set(key, img);
        }
        let screenX = (tx * TILE_SIZE - centerWorld.x) * scale + w / 2.0;
        let screenY = (ty * TILE_SIZE - centerWorld.y) * scale + h / 2.0;
        let pxSize = Math.ceil(tileSpanPx + 0.75);
        img.style.width = pxSize + "px";
        img.style.height = pxSize + "px";
        img.style.transform = "translate3d(" + screenX.toFixed(2) + "px," + screenY.toFixed(2) + "px,0)";
      }
    }

    let self = this;
    this._tiles.forEach(function (tileEl, key) {
      if (!activeKeys.has(key)) {
        if (tileEl.parentNode) tileEl.parentNode.removeChild(tileEl);
        self._tiles.delete(key);
      }
    });
  };

  /** Construct a composite container managing a list of child map layers as a unit. */
  function LayerGroup(layers) {
    this._layers = [];
    this._map = null;
    if (Array.isArray(layers)) {
      for (let i = 0; i < layers.length; i++) this.addLayer(layers[i]);
    }
  }
  /** Append `layer` to this group and mount it if the group is already on a map. */
  LayerGroup.prototype.addLayer = function (layer) {
    if (!layer) return this;
    this._layers.push(layer);
    if (this._map) this._map.addLayer(layer);
    return this;
  };
  /** Unmount and remove all child layers from this group. */
  LayerGroup.prototype.clearLayers = function () {
    if (this._map) {
      for (let i = 0; i < this._layers.length; i++) {
        this._map.removeLayer(this._layers[i]);
      }
    }
    this._layers = [];
    return this;
  };
  /** Mount this layer group onto `map` and return `this`. */
  LayerGroup.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };
  /** Mount every child layer in this group onto `map`. */
  LayerGroup.prototype._onAdd = function (map) {
    this._map = map;
    for (let i = 0; i < this._layers.length; i++) {
      map.addLayer(this._layers[i]);
    }
  };
  /** Unmount every child layer in this group from its active map. */
  LayerGroup.prototype._onRemove = function () {
    if (this._map) {
      for (let i = 0; i < this._layers.length; i++) {
        this._map.removeLayer(this._layers[i]);
      }
    }
    this._map = null;
  };
  /** No-op group update hook (individual child layers update directly on the map). */
  LayerGroup.prototype._update = function () {};

  /** Construct an SVG vector polyline or filled polygon overlay from `[lat, lng]` vertices. */
  function Polyline(latlngs, options) {
    this.latlngs = latlngs || [];
    this.options = Object.assign({
      color: "#FF6B2B",
      weight: 3.5,
      opacity: 1.0,
      fill: false,
      fillColor: "#FF6B2B",
      fillOpacity: 0.25,
      dashArray: null,
      interactive: false,
      className: ""
    }, options || {});
    this._map = null;
    this._path = null;
    this._handlers = {};
  }
  /** Register an event listener (`click`, etc.) on this SVG path. */
  Polyline.prototype.on = function (evt, fn) {
    this._handlers[evt] = fn;
    return this;
  };
  /** Mount this vector path onto `map` and return `this`. */
  Polyline.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };
  /** Create the `<path>` element inside the shared map overlay `<svg>` layer. */
  Polyline.prototype._onAdd = function (map) {
    this._map = map;
    let path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("fill", this.options.fill ? (this.options.fillColor || this.options.color) : "none");
    if (this.options.fill) {
      path.setAttribute("fill-opacity", String(this.options.fillOpacity));
    }
    path.setAttribute("stroke", this.options.color);
    path.setAttribute("stroke-width", String(this.options.weight));
    path.setAttribute("stroke-opacity", String(this.options.opacity));
    path.setAttribute("stroke-linecap", "round");
    path.setAttribute("stroke-linejoin", "round");
    if (this.options.dashArray) {
      path.setAttribute("stroke-dasharray", this.options.dashArray);
    }
    let cls = [];
    if (this.options.interactive) {
      cls.push(this.options.fill ? "cairn-map-wedge-interactive" : "cairn-map-interactive");
    }
    if (this.options.className) cls.push(this.options.className);
    if (cls.length) path.setAttribute("class", cls.join(" "));

    let self = this;
    Object.keys(this._handlers).forEach(function (evName) {
      path.addEventListener(evName, function (e) {
        e.stopPropagation();
        self._handlers[evName](e);
      });
    });

    this._path = path;
    map._svg.appendChild(path);
    this._update();
  };
  /** Remove this `<path>` element from the map overlay `<svg>`. */
  Polyline.prototype._onRemove = function () {
    if (this._path && this._path.parentNode) {
      this._path.parentNode.removeChild(this._path);
    }
    this._path = null;
    this._map = null;
  };
  /** Update stroke/fill style properties on the mounted SVG `<path>`. */
  Polyline.prototype.setStyle = function (style) {
    Object.assign(this.options, style || {});
    if (this._path) {
      if (style.color !== undefined) this._path.setAttribute("stroke", this.options.color);
      if (style.weight !== undefined) this._path.setAttribute("stroke-width", String(this.options.weight));
      if (style.opacity !== undefined) this._path.setAttribute("stroke-opacity", String(this.options.opacity));
      if (style.fillColor !== undefined && this.options.fill) {
        this._path.setAttribute("fill", this.options.fillColor);
      }
      if (style.fillOpacity !== undefined && this.options.fill) {
        this._path.setAttribute("fill-opacity", String(this.options.fillOpacity));
      }
    }
    return this;
  };
  /** Move this SVG `<path>` to the top of the vector overlay stacking order. */
  Polyline.prototype.bringToFront = function () {
    if (this._path && this._path.parentNode) {
      this._path.parentNode.appendChild(this._path);
    }
    return this;
  };
  /** Project `[lat, lng]` vertices into viewport container coordinates and update `d`. */
  Polyline.prototype._update = function () {
    if (!this._map || !this._path || !this.latlngs.length) return;
    let parts = [];
    for (let i = 0; i < this.latlngs.length; i++) {
      let pt = this.latlngs[i];
      let lat = Array.isArray(pt) ? pt[0] : pt.lat;
      let lng = Array.isArray(pt) ? pt[1] : pt.lng;
      let p = this._map.latLngToContainerPoint(lat, lng);
      parts.push((i === 0 ? "M" : "L") + p.x.toFixed(1) + "," + p.y.toFixed(1));
    }
    if (this.options.fill && parts.length > 2) parts.push("Z");
    this._path.setAttribute("d", parts.join(" "));
  };

  /** Construct an HTML `divIcon` pin marker anchored at `[lat, lng]`. */
  function Marker(latlng, options) {
    this._lat = Array.isArray(latlng) ? latlng[0] : latlng.lat;
    this._lng = Array.isArray(latlng) ? latlng[1] : latlng.lng;
    this.options = Object.assign({
      icon: null,
      zIndexOffset: 0,
      title: ""
    }, options || {});
    this._map = null;
    this._el = null;
    this._handlers = {};
  }
  /** Register a DOM event handler (`click`, etc.) on this marker. */
  Marker.prototype.on = function (evt, fn) {
    this._handlers[evt] = fn;
    return this;
  };
  /** Mount this HTML marker onto `map` and return `this`. */
  Marker.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };
  /** Move this marker to a new `[lat, lng]` position and update its transform. */
  Marker.prototype.setLatLng = function (latlng) {
    this._lat = Array.isArray(latlng) ? latlng[0] : latlng.lat;
    this._lng = Array.isArray(latlng) ? latlng[1] : latlng.lng;
    this._update();
    return this;
  };
  /** Return the mounted marker DOM element (or `null` before mounting). */
  Marker.prototype.getElement = function () {
    return this._el;
  };
  /** Create the positioned marker DOM node inside the map marker pane. */
  Marker.prototype._onAdd = function (map) {
    this._map = map;
    let el = document.createElement("div");
    el.className = "cairn-map-marker-el";
    if (this.options.icon && this.options.icon.className) {
      el.className += " " + this.options.icon.className;
    }
    if (this.options.title) el.title = this.options.title;
    if (this.options.icon && this.options.icon.html !== undefined) {
      el.innerHTML = this.options.icon.html;
    }
    let self = this;
    Object.keys(this._handlers).forEach(function (evName) {
      el.addEventListener(evName, function (e) {
        e.stopPropagation();
        self._handlers[evName](e);
      });
    });
    this._el = el;
    map._markerPane.appendChild(el);
    this._update();
  };
  /** Detach the marker DOM node from the map marker pane. */
  Marker.prototype._onRemove = function () {
    if (this._el && this._el.parentNode) {
      this._el.parentNode.removeChild(this._el);
    }
    this._el = null;
    this._map = null;
  };
  /** Position the marker DOM node at its projected viewport pixel coordinates. */
  Marker.prototype._update = function () {
    if (!this._map || !this._el) return;
    let p = this._map.latLngToContainerPoint(this._lat, this._lng);
    this._el.style.zIndex = String(Math.round(p.y) + (this.options.zIndexOffset || 0));
    this._el.style.transform = "translate3d(" + p.x.toFixed(1) + "px," + p.y.toFixed(1) + "px,0) translate(-50%,-50%)";
  };

  /** Construct an interactive 2D slippy map viewport inside `containerOrId`. */
  function CairnMapViewport(containerOrId, options) {
    let el = typeof containerOrId === "string" ? document.getElementById(containerOrId) : containerOrId;
    if (!el) throw new Error("Map container not found");
    this._container = el;
    this.options = Object.assign({
      center: [36.06, -112.14],
      zoom: 12,
      minZoom: 3,
      maxZoom: 19
    }, options || {});

    this._center = {
      lat: Array.isArray(this.options.center) ? this.options.center[0] : this.options.center.lat,
      lng: Array.isArray(this.options.center) ? this.options.center[1] : this.options.center.lng
    };
    this._zoom = this.options.zoom;
    this._layers = new Set();
    this._animFrame = null;
    this._handlers = {};

    el.classList.add("cairn-map-container");
    el.innerHTML = "";

    this._tilePane = document.createElement("div");
    this._tilePane.className = "cairn-map-pane cairn-map-tile-pane";

    this._overlayPane = document.createElement("div");
    this._overlayPane.className = "cairn-map-pane cairn-map-overlay-pane";
    this._svg = document.createElementNS(SVG_NS, "svg");
    this._svg.setAttribute("class", "cairn-map-svg-layer");
    this._overlayPane.appendChild(this._svg);

    this._markerPane = document.createElement("div");
    this._markerPane.className = "cairn-map-pane cairn-map-marker-pane";

    this._uiPane = document.createElement("div");
    this._uiPane.className = "cairn-map-ui-pane";

    el.appendChild(this._tilePane);
    el.appendChild(this._overlayPane);
    el.appendChild(this._markerPane);
    el.appendChild(this._uiPane);

    this._width = el.clientWidth || 640;
    this._height = el.clientHeight || 480;

    this._buildControls();
    this._bindInteractions();

    let self = this;
    if (typeof ResizeObserver !== "undefined") {
      this._ro = new ResizeObserver(function () {
        self.invalidateSize();
      });
      this._ro.observe(el);
    } else {
      window.addEventListener("resize", function () {
        self.invalidateSize();
      });
    }
  }

  /** Subscribe listener `fn` to map lifecycle/UI event `evt`. */
  CairnMapViewport.prototype.on = function (evt, fn) {
    if (!this._handlers[evt]) this._handlers[evt] = [];
    this._handlers[evt].push(fn);
    return this;
  };

  /** Dispatch map event `evt` with `data` to all registered listeners. */
  CairnMapViewport.prototype._fire = function (evt, data) {
    let list = this._handlers[evt];
    if (!list) return;
    for (let i = 0; i < list.length; i++) list[i](data || {});
  };

  /** Create zoom/fit controls, dynamic scale bar, attribution pill, and top-right slot. */
  CairnMapViewport.prototype._buildControls = function () {
    let self = this;
    let tl = document.createElement("div");
    tl.className = "cairn-map-ctrl-top-left";

    let zg = document.createElement("div");
    zg.className = "cairn-map-zoom-group";

    let btnIn = document.createElement("button");
    btnIn.type = "button";
    btnIn.className = "cairn-map-btn";
    btnIn.title = "Zoom in";
    btnIn.setAttribute("aria-label", "Zoom in");
    btnIn.textContent = "+";
    btnIn.addEventListener("click", function () {
      self.setZoom(Math.min(self.options.maxZoom, Math.round(self._zoom + 1)));
    });

    let btnOut = document.createElement("button");
    btnOut.type = "button";
    btnOut.className = "cairn-map-btn";
    btnOut.title = "Zoom out";
    btnOut.setAttribute("aria-label", "Zoom out");
    btnOut.textContent = "−";
    btnOut.addEventListener("click", function () {
      self.setZoom(Math.max(self.options.minZoom, Math.round(self._zoom - 1)));
    });

    let btnFit = document.createElement("button");
    btnFit.type = "button";
    btnFit.className = "cairn-map-btn";
    btnFit.title = "Reset view to active bounds";
    btnFit.setAttribute("aria-label", "Reset view");
    btnFit.textContent = "⊡";
    btnFit.addEventListener("click", function () {
      self._fire("resetview");
    });

    zg.appendChild(btnIn);
    zg.appendChild(btnOut);
    zg.appendChild(btnFit);
    tl.appendChild(zg);

    this._topRight = document.createElement("div");
    this._topRight.className = "cairn-map-ctrl-top-right";

    let bl = document.createElement("div");
    bl.className = "cairn-map-ctrl-bottom-left";
    this._scaleEl = document.createElement("div");
    this._scaleEl.className = "cairn-map-scale-box";
    bl.appendChild(this._scaleEl);

    let br = document.createElement("div");
    br.className = "cairn-map-ctrl-bottom-right";
    this._attribEl = document.createElement("div");
    this._attribEl.className = "cairn-map-attrib";
    br.appendChild(this._attribEl);

    this._uiPane.appendChild(tl);
    this._uiPane.appendChild(this._topRight);
    this._uiPane.appendChild(bl);
    this._uiPane.appendChild(br);
  };

  /** Return the top-right UI control container used for the basemap `<select>`. */
  CairnMapViewport.prototype.getTopRightControlSlot = function () {
    return this._topRight;
  };

  /** Update the bottom-right map attribution text. */
  CairnMapViewport.prototype.setAttribution = function (text) {
    if (this._attribEl) this._attribEl.textContent = text || "";
  };

  /** Bind mouse drag, wheel zoom, double-click zoom, and 1/2-finger touch pan/pinch handlers. */
  CairnMapViewport.prototype._bindInteractions = function () {
    let self = this;
    let el = this._container;
    let dragging = false;
    let lastX = 0;
    let lastY = 0;

    el.addEventListener("mousedown", function (e) {
      if (e.button !== 0 || e.target.closest(".cairn-map-ui-pane") || e.target.closest(".cairn-map-marker-el")) return;
      self._cancelAnim();
      dragging = true;
      lastX = e.clientX;
      lastY = e.clientY;
      el.classList.add("cairn-map-dragging");
    });

    window.addEventListener("mousemove", function (e) {
      if (!dragging) return;
      let dx = e.clientX - lastX;
      let dy = e.clientY - lastY;
      lastX = e.clientX;
      lastY = e.clientY;
      self.panBy(-dx, -dy);
    });

    window.addEventListener("mouseup", function () {
      if (!dragging) return;
      dragging = false;
      el.classList.remove("cairn-map-dragging");
    });

    el.addEventListener("dblclick", function (e) {
      if (e.target.closest(".cairn-map-ui-pane") || e.target.closest(".cairn-map-marker-el")) return;
      let rect = el.getBoundingClientRect();
      self.zoomAroundPoint(e.clientX - rect.left, e.clientY - rect.top, Math.min(self.options.maxZoom, self._zoom + 1));
    });

    el.addEventListener("wheel", function (e) {
      e.preventDefault();
      self._cancelAnim();
      let rect = el.getBoundingClientRect();
      let delta = -e.deltaY * 0.0025;
      delta = clamp(delta, -0.85, 0.85);
      let targetZ = clamp(self._zoom + delta, self.options.minZoom, self.options.maxZoom);
      self.zoomAroundPoint(e.clientX - rect.left, e.clientY - rect.top, targetZ);
    }, { passive: false });

    let pinchDist = 0;
    el.addEventListener("touchstart", function (e) {
      if (e.target.closest(".cairn-map-ui-pane") || e.target.closest(".cairn-map-marker-el")) return;
      self._cancelAnim();
      if (e.touches.length === 1) {
        dragging = true;
        lastX = e.touches[0].clientX;
        lastY = e.touches[0].clientY;
      } else if (e.touches.length === 2) {
        dragging = false;
        pinchDist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
      }
    }, { passive: true });

    el.addEventListener("touchmove", function (e) {
      if (e.touches.length === 1 && dragging) {
        let dx = e.touches[0].clientX - lastX;
        let dy = e.touches[0].clientY - lastY;
        lastX = e.touches[0].clientX;
        lastY = e.touches[0].clientY;
        self.panBy(-dx, -dy);
      } else if (e.touches.length === 2 && pinchDist > 0) {
        let dist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        if (dist > 8) {
          let rect = el.getBoundingClientRect();
          let mx = 0.5 * (e.touches[0].clientX + e.touches[1].clientX) - rect.left;
          let my = 0.5 * (e.touches[0].clientY + e.touches[1].clientY) - rect.top;
          let zDelta = Math.log2(dist / pinchDist);
          pinchDist = dist;
          self.zoomAroundPoint(mx, my, clamp(self._zoom + zDelta, self.options.minZoom, self.options.maxZoom));
        }
      }
    }, { passive: true });

    el.addEventListener("touchend", function () {
      dragging = false;
      pinchDist = 0;
    });
  };

  /** Cancel any active `flyToBounds` `requestAnimationFrame` transition. */
  CairnMapViewport.prototype._cancelAnim = function () {
    if (this._animFrame) {
      cancelAnimationFrame(this._animFrame);
      this._animFrame = null;
    }
  };

  /** Re-measure container dimensions and redraw all active layers. */
  CairnMapViewport.prototype.invalidateSize = function () {
    let w = this._container.clientWidth;
    let h = this._container.clientHeight;
    if (w > 0 && h > 0) {
      this._width = w;
      this._height = h;
      this._redraw();
    }
    return this;
  };

  /** Convert WGS84 `(lat, lng)` to viewport container pixel `{x, y}`. */
  CairnMapViewport.prototype.latLngToContainerPoint = function (lat, lng) {
    let cw = latLngToWorld(this._center.lat, this._center.lng, this._zoom);
    let pw = latLngToWorld(lat, lng, this._zoom);
    return {
      x: pw.x - cw.x + this._width / 2.0,
      y: pw.y - cw.y + this._height / 2.0
    };
  };

  /** Convert viewport container pixel `(x, y)` to WGS84 `{lat, lng}`. */
  CairnMapViewport.prototype.containerPointToLatLng = function (x, y) {
    let cw = latLngToWorld(this._center.lat, this._center.lng, this._zoom);
    return worldToLatLng(cw.x + (x - this._width / 2.0), cw.y + (y - this._height / 2.0), this._zoom);
  };

  /** Pan the map center by `(dx, dy)` viewport pixels and redraw. */
  CairnMapViewport.prototype.panBy = function (dx, dy) {
    let cw = latLngToWorld(this._center.lat, this._center.lng, this._zoom);
    let next = worldToLatLng(cw.x + dx, cw.y + dy, this._zoom);
    this._center = { lat: next.lat, lng: wrapLng(next.lng) };
    this._redraw();
    return this;
  };

  /** Zoom to `targetZoom` while keeping container pixel `(px, py)` anchored. */
  CairnMapViewport.prototype.zoomAroundPoint = function (px, py, targetZoom) {
    let anchor = this.containerPointToLatLng(px, py);
    this._zoom = clamp(targetZoom, this.options.minZoom, this.options.maxZoom);
    let aw = latLngToWorld(anchor.lat, anchor.lng, this._zoom);
    let cwX = aw.x - (px - this._width / 2.0);
    let cwY = aw.y - (py - this._height / 2.0);
    let next = worldToLatLng(cwX, cwY, this._zoom);
    this._center = { lat: next.lat, lng: wrapLng(next.lng) };
    this._redraw();
    return this;
  };

  /** Clamp and apply zoom level `z` around the current center. */
  CairnMapViewport.prototype.setZoom = function (z) {
    this._zoom = clamp(z, this.options.minZoom, this.options.maxZoom);
    this._redraw();
    return this;
  };

  /** Jump immediately to `center` and optional `zoom`. */
  CairnMapViewport.prototype.setView = function (center, zoom) {
    this._cancelAnim();
    let rawLat = Array.isArray(center) ? center[0] : center.lat;
    let rawLng = Array.isArray(center) ? center[1] : center.lng;
    this._center = {
      lat: clamp(rawLat, -MAX_LAT, MAX_LAT),
      lng: wrapLng(rawLng)
    };
    if (zoom !== undefined) {
      this._zoom = clamp(zoom, this.options.minZoom, this.options.maxZoom);
    }
    this._redraw();
    return this;
  };

  /** Compute `{center, zoom}` fitting `bounds` inside padded viewport dimensions. */
  CairnMapViewport.prototype._computeBoundsView = function (bounds, options) {
    let opts = Object.assign({ padding: [44, 44], maxZoom: 17.2 }, options || {});
    let padX = Array.isArray(opts.padding) ? opts.padding[0] : opts.padding;
    let padY = Array.isArray(opts.padding) ? opts.padding[1] : opts.padding;
    let availW = Math.max(80, this._width - 2 * padX);
    let availH = Math.max(80, this._height - 2 * padY);

    let nw0 = latLngToWorld(bounds.maxLat, bounds.minLng, 0);
    let se0 = latLngToWorld(bounds.minLat, bounds.maxLng, 0);
    let spanX = Math.max(1e-6, Math.abs(se0.x - nw0.x));
    let spanY = Math.max(1e-6, Math.abs(se0.y - nw0.y));

    let zx = Math.log2(availW / spanX);
    let zy = Math.log2(availH / spanY);
    let z = clamp(Math.min(zx, zy, opts.maxZoom), this.options.minZoom, this.options.maxZoom);
    let midWorld0X = 0.5 * (nw0.x + se0.x);
    let midWorld0Y = 0.5 * (nw0.y + se0.y);
    let center = worldToLatLng(midWorld0X, midWorld0Y, 0);
    return { center: center, zoom: z };
  };

  /** Fit `boundsInput` immediately without animation. */
  CairnMapViewport.prototype.fitBounds = function (boundsInput, options) {
    let b = boundsInput instanceof LatLngBounds ? boundsInput : new LatLngBounds(boundsInput);
    if (!b.isValid()) return this;
    let target = this._computeBoundsView(b, options);
    return this.setView(target.center, target.zoom);
  };

  /** Animate viewport smoothly to `boundsInput` (respecting `prefers-reduced-motion`). */
  CairnMapViewport.prototype.flyToBounds = function (boundsInput, options) {
    let b = boundsInput instanceof LatLngBounds ? boundsInput : new LatLngBounds(boundsInput);
    if (!b.isValid()) return this;
    let opts = Object.assign({ duration: 0.42 }, options || {});
    let target = this._computeBoundsView(b, opts);
    let reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced || opts.duration <= 0.05) {
      return this.setView(target.center, target.zoom);
    }

    this._cancelAnim();
    let startLat = this._center.lat;
    let startLng = this._center.lng;
    let startZ = this._zoom;
    let t0 = performance.now();
    let durMs = opts.duration * 1000.0;
    let self = this;

    /** Advance cubic ease-out `flyToBounds` interpolation frame at timestamp `now`. */
    function step(now) {
      let u = clamp((now - t0) / durMs, 0, 1);
      let ease = 1 - Math.pow(1 - u, 3);
      self._center = {
        lat: startLat + (target.center.lat - startLat) * ease,
        lng: startLng + (target.center.lng - startLng) * ease
      };
      self._zoom = startZ + (target.zoom - startZ) * ease;
      self._redraw();
      if (u < 1) {
        self._animFrame = requestAnimationFrame(step);
      } else {
        self._animFrame = null;
      }
    }
    this._animFrame = requestAnimationFrame(step);
    return this;
  };

  /** Mount `layer` onto this map if not already present. */
  CairnMapViewport.prototype.addLayer = function (layer) {
    if (!layer || this._layers.has(layer)) return this;
    this._layers.add(layer);
    if (layer._onAdd) layer._onAdd(this);
    return this;
  };

  /** Unmount and remove `layer` from this map. */
  CairnMapViewport.prototype.removeLayer = function (layer) {
    if (!layer || !this._layers.has(layer)) return this;
    if (layer._onRemove) layer._onRemove(this);
    this._layers.delete(layer);
    return this;
  };

  /** Recompute imperial (`ft` / `mi`) ground-resolution scale bar width and label. */
  CairnMapViewport.prototype._updateScaleBar = function () {
    if (!this._scaleEl) return;
    let metersPerPx = Math.max(
      1e-6,
      (Math.cos((this._center.lat * Math.PI) / 180.0) * 2.0 * Math.PI * EARTH_R) / (TILE_SIZE * Math.pow(2, this._zoom))
    );
    let maxMeters = metersPerPx * 115;
    let feet = maxMeters * 3.2808399;
    let label = "";
    let barPx = 80;
    if (feet >= 5280 * 0.25) {
      let miles = feet / 5280.0;
      let niceMi = [0.25, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000];
      let chosenMi = niceMi[0];
      for (let i = 0; i < niceMi.length; i++) {
        if (niceMi[i] <= miles) chosenMi = niceMi[i];
      }
      barPx = Math.max(1, Math.round((chosenMi * 1609.344) / metersPerPx));
      label = chosenMi + " mi";
    } else {
      let niceFt = [10, 20, 50, 100, 200, 500, 1000, 2000];
      let chosenFt = niceFt[0];
      for (let j = 0; j < niceFt.length; j++) {
        if (niceFt[j] <= feet) chosenFt = niceFt[j];
      }
      barPx = Math.max(1, Math.round((chosenFt / 3.2808399) / metersPerPx));
      label = chosenFt + " ft";
    }
    this._scaleEl.style.width = barPx + "px";
    this._scaleEl.textContent = label;
  };

  /** Redraw all mounted layers, attribution text, and dynamic scale bar. */
  CairnMapViewport.prototype._redraw = function () {
    let attrib = "";
    this._layers.forEach(function (layer) {
      if (layer._update) layer._update();
      if (layer.options && layer.options.attribution && !attrib) {
        attrib = layer.options.attribution;
      }
    });
    this.setAttribution(attrib);
    this._updateScaleBar();
  };

  global.CairnMap = {
    map: function (id, opts) { return new CairnMapViewport(id, opts); },
    tileLayer: function (url, opts) { return new TileLayer(url, opts); },
    gridLayer: function (opts) { return new TileLayer("", Object.assign({ isGrid: true }, opts || {})); },
    layerGroup: function (layers) { return new LayerGroup(layers); },
    polyline: function (latlngs, opts) { return new Polyline(latlngs, opts); },
    polygon: function (latlngs, opts) { return new Polyline(latlngs, Object.assign({ fill: true }, opts || {})); },
    marker: function (latlng, opts) { return new Marker(latlng, opts); },
    divIcon: function (opts) { return Object.assign({ html: "", className: "" }, opts || {}); },
    latLngBounds: function (pts) { return new LatLngBounds(pts); }
  };
})(window);
