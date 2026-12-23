/*!
 * cairn-log :: Self-Contained Leaflet 2D Slippy Map Engine (EPSG:3857)
 * Zero external image dependencies, file:// and https:// compatible, maxNativeZoom overzooming.
 */
(function (global) {
  "use strict";

  var TILE_SIZE = 256;
  var MAX_LAT = 85.05112878;
  var EARTH_R = 6378137.0;
  var SVG_NS = "http://www.w3.org/2000/svg";

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function latLngToWorld(lat, lng, zoom) {
    var scale = TILE_SIZE * Math.pow(2, zoom);
    var cLat = clamp(lat, -MAX_LAT, MAX_LAT);
    var x = ((lng + 180.0) / 360.0) * scale;
    var sinLat = Math.sin((cLat * Math.PI) / 180.0);
    var y = (0.5 - Math.log((1.0 + sinLat) / (1.0 - sinLat)) / (4.0 * Math.PI)) * scale;
    return { x: x, y: y };
  }

  function worldToLatLng(wx, wy, zoom) {
    var scale = TILE_SIZE * Math.pow(2, zoom);
    var lng = (wx / scale) * 360.0 - 180.0;
    var n = Math.PI - (2.0 * Math.PI * wy) / scale;
    var lat = (180.0 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
    return { lat: clamp(lat, -MAX_LAT, MAX_LAT), lng: lng };
  }

  function LatLngBounds(points) {
    this.minLat = Infinity;
    this.maxLat = -Infinity;
    this.minLng = Infinity;
    this.maxLng = -Infinity;
    if (Array.isArray(points)) {
      for (var i = 0; i < points.length; i++) {
        this.extend(points[i]);
      }
    }
  }
  LatLngBounds.prototype.extend = function (pt) {
    if (!pt) return this;
    var lat = Array.isArray(pt) ? pt[0] : pt.lat;
    var lng = Array.isArray(pt) ? pt[1] : pt.lng;
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return this;
    if (lat < this.minLat) this.minLat = lat;
    if (lat > this.maxLat) this.maxLat = lat;
    if (lng < this.minLng) this.minLng = lng;
    if (lng > this.maxLng) this.maxLng = lng;
    return this;
  };
  LatLngBounds.prototype.isValid = function () {
    return Number.isFinite(this.minLat) && Number.isFinite(this.minLng);
  };
  LatLngBounds.prototype.getCenter = function () {
    return {
      lat: 0.5 * (this.minLat + this.maxLat),
      lng: 0.5 * (this.minLng + this.maxLng)
    };
  };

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

  TileLayer.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };

  TileLayer.prototype._onAdd = function (map) {
    this._map = map;
    var el = document.createElement("div");
    el.className = "leaflet-pane";
    el.style.zIndex = String(100 + (this.options.zIndex || 1));
    el.style.opacity = String(this.options.opacity);
    if (this.options.isGrid) {
      var cv = document.createElement("canvas");
      cv.className = "leaflet-grid-canvas";
      el.appendChild(cv);
      this._canvas = cv;
    }
    this._container = el;
    map._tilePane.appendChild(el);
    this._update();
  };

  TileLayer.prototype._onRemove = function () {
    if (this._container && this._container.parentNode) {
      this._container.parentNode.removeChild(this._container);
    }
    this._tiles.clear();
    this._container = null;
    this._canvas = null;
    this._map = null;
  };

  TileLayer.prototype._renderGrid = function () {
    var map = this._map;
    var cv = this._canvas;
    if (!map || !cv) return;
    var w = map._width;
    var h = map._height;
    if (w <= 0 || h <= 0) return;
    var dpr = window.devicePixelRatio || 1;
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    var ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    var grad = ctx.createLinearGradient(0, 0, 0, h);
    grad.addColorStop(0, "#101824");
    grad.addColorStop(1, "#162131");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, w, h);

    var tl = map.containerPointToLatLng(0, 0);
    var br = map.containerPointToLatLng(w, h);
    var spanDeg = Math.abs(br.lng - tl.lng);
    var step = 0.01;
    var steps = [0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0];
    for (var i = 0; i < steps.length; i++) {
      if (spanDeg / steps[i] <= 7) {
        step = steps[i];
        break;
      }
    }

    ctx.strokeStyle = "rgba(148, 163, 184, 0.16)";
    ctx.lineWidth = 1;
    ctx.fillStyle = "rgba(148, 163, 184, 0.58)";
    ctx.font = "10px ui-monospace, SFMono-Regular, Consolas, monospace";

    var lngStart = Math.floor(Math.min(tl.lng, br.lng) / step) * step;
    var lngEnd = Math.ceil(Math.max(tl.lng, br.lng) / step) * step;
    for (var lng = lngStart; lng <= lngEnd + 1e-9; lng += step) {
      var ptX = map.latLngToContainerPoint(tl.lat, lng);
      ctx.beginPath();
      ctx.moveTo(Math.round(ptX.x) + 0.5, 0);
      ctx.lineTo(Math.round(ptX.x) + 0.5, h);
      ctx.stroke();
      ctx.fillText(lng.toFixed(step < 0.01 ? 3 : 2) + "°", ptX.x + 4, 14);
    }

    var latStart = Math.floor(Math.min(tl.lat, br.lat) / step) * step;
    var latEnd = Math.ceil(Math.max(tl.lat, br.lat) / step) * step;
    for (var lat = latStart; lat <= latEnd + 1e-9; lat += step) {
      var ptY = map.latLngToContainerPoint(lat, tl.lng);
      ctx.beginPath();
      ctx.moveTo(0, Math.round(ptY.y) + 0.5);
      ctx.lineTo(w, Math.round(ptY.y) + 0.5);
      ctx.stroke();
      ctx.fillText(lat.toFixed(step < 0.01 ? 3 : 2) + "°", 6, ptY.y - 4);
    }
  };

  TileLayer.prototype._update = function () {
    var map = this._map;
    if (!map || !this._container) return;
    if (this.options.isGrid) {
      this._renderGrid();
      return;
    }
    var w = map._width;
    var h = map._height;
    if (w <= 0 || h <= 0) return;

    var z = map._zoom;
    var zInt = Math.max(this.options.minZoom, Math.min(this.options.maxZoom, Math.round(z)));
    var nativeZ = Math.min(zInt, this.options.maxNativeZoom || zInt);
    var scale = Math.pow(2, z - nativeZ);
    var tileSpanPx = TILE_SIZE * scale;
    var maxTileIdx = Math.pow(2, nativeZ);

    var centerWorld = latLngToWorld(map._center.lat, map._center.lng, nativeZ);
    var halfW = (w / 2.0) / scale;
    var halfH = (h / 2.0) / scale;

    var minWorldX = centerWorld.x - halfW;
    var maxWorldX = centerWorld.x + halfW;
    var minWorldY = centerWorld.y - halfH;
    var maxWorldY = centerWorld.y + halfH;

    var minTx = Math.floor(minWorldX / TILE_SIZE);
    var maxTx = Math.floor(maxWorldX / TILE_SIZE);
    var minTy = Math.max(0, Math.floor(minWorldY / TILE_SIZE));
    var maxTy = Math.min(maxTileIdx - 1, Math.floor(maxWorldY / TILE_SIZE));

    var activeKeys = new Set();
    for (var ty = minTy; ty <= maxTy; ty++) {
      for (var tx = minTx; tx <= maxTx; tx++) {
        var wrappedX = ((tx % maxTileIdx) + maxTileIdx) % maxTileIdx;
        var key = nativeZ + "/" + tx + "/" + ty;
        activeKeys.add(key);
        var img = this._tiles.get(key);
        if (!img) {
          img = document.createElement("img");
          img.className = "leaflet-tile";
          img.alt = "";
          img.decoding = "async";
          img.referrerPolicy = "no-referrer-when-downgrade";
          var subs = this.options.subdomains || ["a", "b", "c"];
          var s = subs[Math.abs(tx + ty) % subs.length];
          var url = this.urlTemplate
            .replace("{s}", s)
            .replace("{z}", String(nativeZ))
            .replace("{x}", String(wrappedX))
            .replace("{y}", String(ty));
          (function (tileEl) {
            tileEl.onload = function () {
              tileEl.classList.add("leaflet-tile-loaded");
            };
            tileEl.onerror = function () {
              tileEl.style.display = "none";
            };
          })(img);
          img.src = url;
          this._container.appendChild(img);
          this._tiles.set(key, img);
        }
        var screenX = (tx * TILE_SIZE - centerWorld.x) * scale + w / 2.0;
        var screenY = (ty * TILE_SIZE - centerWorld.y) * scale + h / 2.0;
        var pxSize = Math.ceil(tileSpanPx + 0.75);
        img.style.width = pxSize + "px";
        img.style.height = pxSize + "px";
        img.style.transform = "translate3d(" + screenX.toFixed(2) + "px," + screenY.toFixed(2) + "px,0)";
      }
    }

    var self = this;
    this._tiles.forEach(function (tileEl, key) {
      if (!activeKeys.has(key)) {
        if (tileEl.parentNode) tileEl.parentNode.removeChild(tileEl);
        self._tiles.delete(key);
      }
    });
  };

  function LayerGroup(layers) {
    this._layers = [];
    this._map = null;
    if (Array.isArray(layers)) {
      for (var i = 0; i < layers.length; i++) this.addLayer(layers[i]);
    }
  }
  LayerGroup.prototype.addLayer = function (layer) {
    if (!layer) return this;
    this._layers.push(layer);
    if (this._map) this._map.addLayer(layer);
    return this;
  };
  LayerGroup.prototype.clearLayers = function () {
    if (this._map) {
      for (var i = 0; i < this._layers.length; i++) {
        this._map.removeLayer(this._layers[i]);
      }
    }
    this._layers = [];
    return this;
  };
  LayerGroup.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };
  LayerGroup.prototype._onAdd = function (map) {
    this._map = map;
    for (var i = 0; i < this._layers.length; i++) {
      map.addLayer(this._layers[i]);
    }
  };
  LayerGroup.prototype._onRemove = function () {
    if (this._map) {
      for (var i = 0; i < this._layers.length; i++) {
        this._map.removeLayer(this._layers[i]);
      }
    }
    this._map = null;
  };
  LayerGroup.prototype._update = function () {};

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
  Polyline.prototype.on = function (evt, fn) {
    this._handlers[evt] = fn;
    return this;
  };
  Polyline.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };
  Polyline.prototype._onAdd = function (map) {
    this._map = map;
    var path = document.createElementNS(SVG_NS, "path");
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
    var cls = [];
    if (this.options.interactive) {
      cls.push(this.options.fill ? "leaflet-wedge-interactive" : "leaflet-interactive");
    }
    if (this.options.className) cls.push(this.options.className);
    if (cls.length) path.setAttribute("class", cls.join(" "));

    var self = this;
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
  Polyline.prototype._onRemove = function () {
    if (this._path && this._path.parentNode) {
      this._path.parentNode.removeChild(this._path);
    }
    this._path = null;
    this._map = null;
  };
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
  Polyline.prototype.bringToFront = function () {
    if (this._path && this._path.parentNode) {
      this._path.parentNode.appendChild(this._path);
    }
    return this;
  };
  Polyline.prototype._update = function () {
    if (!this._map || !this._path || !this.latlngs.length) return;
    var parts = [];
    for (var i = 0; i < this.latlngs.length; i++) {
      var pt = this.latlngs[i];
      var lat = Array.isArray(pt) ? pt[0] : pt.lat;
      var lng = Array.isArray(pt) ? pt[1] : pt.lng;
      var p = this._map.latLngToContainerPoint(lat, lng);
      parts.push((i === 0 ? "M" : "L") + p.x.toFixed(1) + "," + p.y.toFixed(1));
    }
    if (this.options.fill && parts.length > 2) parts.push("Z");
    this._path.setAttribute("d", parts.join(" "));
  };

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
  Marker.prototype.on = function (evt, fn) {
    this._handlers[evt] = fn;
    return this;
  };
  Marker.prototype.addTo = function (map) {
    map.addLayer(this);
    return this;
  };
  Marker.prototype.setLatLng = function (latlng) {
    this._lat = Array.isArray(latlng) ? latlng[0] : latlng.lat;
    this._lng = Array.isArray(latlng) ? latlng[1] : latlng.lng;
    this._update();
    return this;
  };
  Marker.prototype.getElement = function () {
    return this._el;
  };
  Marker.prototype._onAdd = function (map) {
    this._map = map;
    var el = document.createElement("div");
    el.className = "leaflet-marker-el";
    if (this.options.icon && this.options.icon.className) {
      el.className += " " + this.options.icon.className;
    }
    if (this.options.title) el.title = this.options.title;
    if (this.options.icon && this.options.icon.html !== undefined) {
      el.innerHTML = this.options.icon.html;
    }
    var self = this;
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
  Marker.prototype._onRemove = function () {
    if (this._el && this._el.parentNode) {
      this._el.parentNode.removeChild(this._el);
    }
    this._el = null;
    this._map = null;
  };
  Marker.prototype._update = function () {
    if (!this._map || !this._el) return;
    var p = this._map.latLngToContainerPoint(this._lat, this._lng);
    this._el.style.zIndex = String(Math.round(p.y) + (this.options.zIndexOffset || 0));
    this._el.style.transform = "translate3d(" + p.x.toFixed(1) + "px," + p.y.toFixed(1) + "px,0) translate(-50%,-50%)";
  };

  function CairnMap(containerOrId, options) {
    var el = typeof containerOrId === "string" ? document.getElementById(containerOrId) : containerOrId;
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

    el.classList.add("leaflet-container");
    el.innerHTML = "";

    this._tilePane = document.createElement("div");
    this._tilePane.className = "leaflet-pane leaflet-tile-pane";

    this._overlayPane = document.createElement("div");
    this._overlayPane.className = "leaflet-pane leaflet-overlay-pane";
    this._svg = document.createElementNS(SVG_NS, "svg");
    this._svg.setAttribute("class", "leaflet-svg-layer");
    this._overlayPane.appendChild(this._svg);

    this._markerPane = document.createElement("div");
    this._markerPane.className = "leaflet-pane leaflet-marker-pane";

    this._uiPane = document.createElement("div");
    this._uiPane.className = "leaflet-ui-pane";

    el.appendChild(this._tilePane);
    el.appendChild(this._overlayPane);
    el.appendChild(this._markerPane);
    el.appendChild(this._uiPane);

    this._width = el.clientWidth || 640;
    this._height = el.clientHeight || 480;

    this._buildControls();
    this._bindInteractions();

    var self = this;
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

  CairnMap.prototype.on = function (evt, fn) {
    if (!this._handlers[evt]) this._handlers[evt] = [];
    this._handlers[evt].push(fn);
    return this;
  };

  CairnMap.prototype._fire = function (evt, data) {
    var list = this._handlers[evt];
    if (!list) return;
    for (var i = 0; i < list.length; i++) list[i](data || {});
  };

  CairnMap.prototype._buildControls = function () {
    var self = this;
    var tl = document.createElement("div");
    tl.className = "leaflet-ctrl-top-left";

    var zg = document.createElement("div");
    zg.className = "leaflet-zoom-group";

    var btnIn = document.createElement("button");
    btnIn.type = "button";
    btnIn.className = "leaflet-btn";
    btnIn.title = "Zoom in";
    btnIn.setAttribute("aria-label", "Zoom in");
    btnIn.textContent = "+";
    btnIn.addEventListener("click", function () {
      self.setZoom(Math.min(self.options.maxZoom, Math.round(self._zoom + 1)));
    });

    var btnOut = document.createElement("button");
    btnOut.type = "button";
    btnOut.className = "leaflet-btn";
    btnOut.title = "Zoom out";
    btnOut.setAttribute("aria-label", "Zoom out");
    btnOut.textContent = "−";
    btnOut.addEventListener("click", function () {
      self.setZoom(Math.max(self.options.minZoom, Math.round(self._zoom - 1)));
    });

    var btnFit = document.createElement("button");
    btnFit.type = "button";
    btnFit.className = "leaflet-btn";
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
    this._topRight.className = "leaflet-ctrl-top-right";

    var bl = document.createElement("div");
    bl.className = "leaflet-ctrl-bottom-left";
    this._scaleEl = document.createElement("div");
    this._scaleEl.className = "leaflet-scale-box";
    bl.appendChild(this._scaleEl);

    var br = document.createElement("div");
    br.className = "leaflet-ctrl-bottom-right";
    this._attribEl = document.createElement("div");
    this._attribEl.className = "leaflet-attrib";
    br.appendChild(this._attribEl);

    this._uiPane.appendChild(tl);
    this._uiPane.appendChild(this._topRight);
    this._uiPane.appendChild(bl);
    this._uiPane.appendChild(br);
  };

  CairnMap.prototype.getTopRightControlSlot = function () {
    return this._topRight;
  };

  CairnMap.prototype.setAttribution = function (text) {
    if (this._attribEl) this._attribEl.textContent = text || "";
  };

  CairnMap.prototype._bindInteractions = function () {
    var self = this;
    var el = this._container;
    var dragging = false;
    var lastX = 0;
    var lastY = 0;

    el.addEventListener("mousedown", function (e) {
      if (e.button !== 0 || e.target.closest(".leaflet-ui-pane") || e.target.closest(".leaflet-marker-el")) return;
      self._cancelAnim();
      dragging = true;
      lastX = e.clientX;
      lastY = e.clientY;
      el.classList.add("leaflet-dragging");
    });

    window.addEventListener("mousemove", function (e) {
      if (!dragging) return;
      var dx = e.clientX - lastX;
      var dy = e.clientY - lastY;
      lastX = e.clientX;
      lastY = e.clientY;
      self.panBy(-dx, -dy);
    });

    window.addEventListener("mouseup", function () {
      if (!dragging) return;
      dragging = false;
      el.classList.remove("leaflet-dragging");
    });

    el.addEventListener("dblclick", function (e) {
      if (e.target.closest(".leaflet-ui-pane") || e.target.closest(".leaflet-marker-el")) return;
      var rect = el.getBoundingClientRect();
      self.zoomAroundPoint(e.clientX - rect.left, e.clientY - rect.top, Math.min(self.options.maxZoom, self._zoom + 1));
    });

    el.addEventListener("wheel", function (e) {
      e.preventDefault();
      self._cancelAnim();
      var rect = el.getBoundingClientRect();
      var delta = -e.deltaY * 0.0025;
      delta = clamp(delta, -0.85, 0.85);
      var targetZ = clamp(self._zoom + delta, self.options.minZoom, self.options.maxZoom);
      self.zoomAroundPoint(e.clientX - rect.left, e.clientY - rect.top, targetZ);
    }, { passive: false });

    var pinchDist = 0;
    el.addEventListener("touchstart", function (e) {
      if (e.target.closest(".leaflet-ui-pane") || e.target.closest(".leaflet-marker-el")) return;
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
        var dx = e.touches[0].clientX - lastX;
        var dy = e.touches[0].clientY - lastY;
        lastX = e.touches[0].clientX;
        lastY = e.touches[0].clientY;
        self.panBy(-dx, -dy);
      } else if (e.touches.length === 2 && pinchDist > 0) {
        var dist = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        if (dist > 8) {
          var rect = el.getBoundingClientRect();
          var mx = 0.5 * (e.touches[0].clientX + e.touches[1].clientX) - rect.left;
          var my = 0.5 * (e.touches[0].clientY + e.touches[1].clientY) - rect.top;
          var zDelta = Math.log2(dist / pinchDist);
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

  CairnMap.prototype._cancelAnim = function () {
    if (this._animFrame) {
      cancelAnimationFrame(this._animFrame);
      this._animFrame = null;
    }
  };

  CairnMap.prototype.invalidateSize = function () {
    var w = this._container.clientWidth;
    var h = this._container.clientHeight;
    if (w > 0 && h > 0) {
      this._width = w;
      this._height = h;
      this._redraw();
    }
    return this;
  };

  CairnMap.prototype.latLngToContainerPoint = function (lat, lng) {
    var cw = latLngToWorld(this._center.lat, this._center.lng, this._zoom);
    var pw = latLngToWorld(lat, lng, this._zoom);
    return {
      x: pw.x - cw.x + this._width / 2.0,
      y: pw.y - cw.y + this._height / 2.0
    };
  };

  CairnMap.prototype.containerPointToLatLng = function (x, y) {
    var cw = latLngToWorld(this._center.lat, this._center.lng, this._zoom);
    return worldToLatLng(cw.x + (x - this._width / 2.0), cw.y + (y - this._height / 2.0), this._zoom);
  };

  CairnMap.prototype.panBy = function (dx, dy) {
    var cw = latLngToWorld(this._center.lat, this._center.lng, this._zoom);
    this._center = worldToLatLng(cw.x + dx, cw.y + dy, this._zoom);
    this._redraw();
    return this;
  };

  CairnMap.prototype.zoomAroundPoint = function (px, py, targetZoom) {
    var anchor = this.containerPointToLatLng(px, py);
    this._zoom = clamp(targetZoom, this.options.minZoom, this.options.maxZoom);
    var aw = latLngToWorld(anchor.lat, anchor.lng, this._zoom);
    var cwX = aw.x - (px - this._width / 2.0);
    var cwY = aw.y - (py - this._height / 2.0);
    this._center = worldToLatLng(cwX, cwY, this._zoom);
    this._redraw();
    return this;
  };

  CairnMap.prototype.setZoom = function (z) {
    this._zoom = clamp(z, this.options.minZoom, this.options.maxZoom);
    this._redraw();
    return this;
  };

  CairnMap.prototype.setView = function (center, zoom) {
    this._cancelAnim();
    this._center = {
      lat: Array.isArray(center) ? center[0] : center.lat,
      lng: Array.isArray(center) ? center[1] : center.lng
    };
    if (zoom !== undefined) {
      this._zoom = clamp(zoom, this.options.minZoom, this.options.maxZoom);
    }
    this._redraw();
    return this;
  };

  CairnMap.prototype._computeBoundsView = function (bounds, options) {
    var opts = Object.assign({ padding: [44, 44], maxZoom: 17.2 }, options || {});
    var padX = Array.isArray(opts.padding) ? opts.padding[0] : opts.padding;
    var padY = Array.isArray(opts.padding) ? opts.padding[1] : opts.padding;
    var availW = Math.max(80, this._width - 2 * padX);
    var availH = Math.max(80, this._height - 2 * padY);

    var nw0 = latLngToWorld(bounds.maxLat, bounds.minLng, 0);
    var se0 = latLngToWorld(bounds.minLat, bounds.maxLng, 0);
    var spanX = Math.max(1e-6, Math.abs(se0.x - nw0.x));
    var spanY = Math.max(1e-6, Math.abs(se0.y - nw0.y));

    var zx = Math.log2(availW / spanX);
    var zy = Math.log2(availH / spanY);
    var z = clamp(Math.min(zx, zy, opts.maxZoom), this.options.minZoom, this.options.maxZoom);
    var midWorld0X = 0.5 * (nw0.x + se0.x);
    var midWorld0Y = 0.5 * (nw0.y + se0.y);
    var center = worldToLatLng(midWorld0X, midWorld0Y, 0);
    return { center: center, zoom: z };
  };

  CairnMap.prototype.fitBounds = function (boundsInput, options) {
    var b = boundsInput instanceof LatLngBounds ? boundsInput : new LatLngBounds(boundsInput);
    if (!b.isValid()) return this;
    var target = this._computeBoundsView(b, options);
    return this.setView(target.center, target.zoom);
  };

  CairnMap.prototype.flyToBounds = function (boundsInput, options) {
    var b = boundsInput instanceof LatLngBounds ? boundsInput : new LatLngBounds(boundsInput);
    if (!b.isValid()) return this;
    var opts = Object.assign({ duration: 0.42 }, options || {});
    var target = this._computeBoundsView(b, opts);
    var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced || opts.duration <= 0.05) {
      return this.setView(target.center, target.zoom);
    }

    this._cancelAnim();
    var startLat = this._center.lat;
    var startLng = this._center.lng;
    var startZ = this._zoom;
    var t0 = performance.now();
    var durMs = opts.duration * 1000.0;
    var self = this;

    function step(now) {
      var u = clamp((now - t0) / durMs, 0, 1);
      var ease = 1 - Math.pow(1 - u, 3);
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

  CairnMap.prototype.addLayer = function (layer) {
    if (!layer || this._layers.has(layer)) return this;
    this._layers.add(layer);
    if (layer._onAdd) layer._onAdd(this);
    return this;
  };

  CairnMap.prototype.removeLayer = function (layer) {
    if (!layer || !this._layers.has(layer)) return this;
    if (layer._onRemove) layer._onRemove(this);
    this._layers.delete(layer);
    return this;
  };

  CairnMap.prototype._updateScaleBar = function () {
    if (!this._scaleEl) return;
    var metersPerPx = (Math.cos((this._center.lat * Math.PI) / 180.0) * 2.0 * Math.PI * EARTH_R) / (TILE_SIZE * Math.pow(2, this._zoom));
    var maxMeters = metersPerPx * 105;
    var feet = maxMeters * 3.2808399;
    var label = "";
    var barPx = 80;
    if (feet >= 5280 * 0.4) {
      var miles = feet / 5280.0;
      var niceMi = [0.25, 0.5, 1, 2, 5, 10, 20, 50, 100];
      var chosenMi = niceMi[0];
      for (var i = 0; i < niceMi.length; i++) {
        if (niceMi[i] <= miles) chosenMi = niceMi[i];
      }
      barPx = Math.round((chosenMi * 1609.344) / metersPerPx);
      label = chosenMi + " mi";
    } else {
      var niceFt = [50, 100, 200, 500, 1000, 2000];
      var chosenFt = niceFt[0];
      for (var j = 0; j < niceFt.length; j++) {
        if (niceFt[j] <= feet) chosenFt = niceFt[j];
      }
      barPx = Math.round((chosenFt / 3.2808399) / metersPerPx);
      label = chosenFt + " ft";
    }
    this._scaleEl.style.width = clamp(barPx, 42, 130) + "px";
    this._scaleEl.textContent = label;
  };

  CairnMap.prototype._redraw = function () {
    var attrib = "";
    this._layers.forEach(function (layer) {
      if (layer._update) layer._update();
      if (layer.options && layer.options.attribution && !attrib) {
        attrib = layer.options.attribution;
      }
    });
    if (attrib) this.setAttribution(attrib);
    this._updateScaleBar();
  };

  global.L = {
    version: "1.9.4-cairn-2d",
    map: function (id, opts) { return new CairnMap(id, opts); },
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
