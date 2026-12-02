/* 零外网依赖标准 ISO/IEC 18004 QR Code SVG 生成器（Byte Mode, ECC Level M, Version 1–10，支持最长 213 字节 UTF-8 URL） */
(function (global) {
  "use strict";

  // ECC Level M 参数表（Version 1..10）：[总数据字节数, 每块EC字节数, 组1块数, 组1数据字节, 组2块数, 组2数据字节]
  const VER_M = [
    null,
    [16, 10, 1, 16, 0, 0],   // V1 (21x21)
    [28, 16, 1, 28, 0, 0],   // V2 (25x25)
    [44, 26, 1, 44, 0, 0],   // V3 (29x29)
    [64, 18, 2, 32, 0, 0],   // V4 (33x33)
    [86, 24, 2, 43, 0, 0],   // V5 (37x37)
    [108, 16, 4, 27, 0, 0],  // V6 (41x41)
    [124, 18, 4, 31, 0, 0],  // V7 (45x45)
    [154, 22, 2, 38, 2, 39], // V8 (49x49)
    [182, 22, 3, 36, 2, 37], // V9 (53x53)
    [216, 26, 4, 43, 1, 44], // V10 (57x57)
  ];

  // 对齐图案中心坐标表（Version 1..10）
  const ALIGN_POS = [
    null,
    [],
    [6, 18],
    [6, 22],
    [6, 26],
    [6, 30],
    [6, 34],
    [6, 22, 38],
    [6, 24, 42],
    [6, 26, 46],
    [6, 28, 50],
  ];

  // GF(256) 乘法（本原多项式 0x11d）
  const GF_EXP = new Uint8Array(512);
  const GF_LOG = new Uint8Array(256);
  {
    let x = 1;
    for (let i = 0; i < 255; i++) {
      GF_EXP[i] = x;
      GF_LOG[x] = i;
      x = (x << 1) ^ (x & 0x80 ? 0x11d : 0);
    }
    for (let i = 255; i < 512; i++) GF_EXP[i] = GF_EXP[i - 255];
  }

  function gfMul(a, b) {
    return a === 0 || b === 0 ? 0 : GF_EXP[GF_LOG[a] + GF_LOG[b]];
  }

  function rsGenerator(degree) {
    let poly = [1];
    for (let i = 0; i < degree; i++) {
      const next = new Array(poly.length + 1).fill(0);
      const root = GF_EXP[i];
      for (let j = 0; j < poly.length; j++) {
        next[j] ^= poly[j];
        next[j + 1] ^= gfMul(poly[j], root);
      }
      poly = next;
    }
    return poly;
  }

  function rsEncode(data, ecLen) {
    const gen = rsGenerator(ecLen);
    const rem = new Uint8Array(ecLen);
    for (let i = 0; i < data.length; i++) {
      const factor = data[i] ^ rem[0];
      for (let j = 0; j < ecLen - 1; j++) rem[j] = rem[j + 1];
      rem[ecLen - 1] = 0;
      if (factor !== 0) {
        for (let j = 0; j < ecLen; j++) {
          rem[j] ^= gfMul(gen[j + 1], factor);
        }
      }
    }
    return rem;
  }

  function encodeDataBytes(utf8Bytes) {
    let ver = 0;
    for (let v = 1; v <= 10; v++) {
      const countBits = v <= 9 ? 8 : 16;
      const capBits = VER_M[v][0] * 8;
      if (4 + countBits + utf8Bytes.length * 8 <= capBits) {
        ver = v;
        break;
      }
    }
    if (!ver) throw new Error("二维码内容过长（最多支持 213 字节）");

    const [totalDataBytes, ecPerBlock, g1Blocks, g1Len, g2Blocks, g2Len] = VER_M[ver];
    const bits = [];
    const pushBits = (val, len) => {
      for (let i = len - 1; i >= 0; i--) bits.push((val >>> i) & 1);
    };

    // Byte mode (0100)
    pushBits(0b0100, 4);
    pushBits(utf8Bytes.length, ver <= 9 ? 8 : 16);
    for (let i = 0; i < utf8Bytes.length; i++) pushBits(utf8Bytes[i], 8);

    // Terminator + byte alignment
    const totalBits = totalDataBytes * 8;
    const termLen = Math.min(4, totalBits - bits.length);
    pushBits(0, termLen);
    while (bits.length % 8 !== 0) bits.push(0);

    const codewords = [];
    for (let i = 0; i < bits.length; i += 8) {
      let b = 0;
      for (let j = 0; j < 8; j++) b = (b << 1) | bits[i + j];
      codewords.push(b);
    }
    let padToggle = 0;
    while (codewords.length < totalDataBytes) {
      codewords.push(padToggle === 0 ? 0xec : 0x11);
      padToggle ^= 1;
    }

    // 分块计算 Reed-Solomon 并按标准交织
    const dataBlocks = [];
    const ecBlocks = [];
    let offset = 0;
    for (let i = 0; i < g1Blocks; i++) {
      const blk = codewords.slice(offset, offset + g1Len);
      offset += g1Len;
      dataBlocks.push(blk);
      ecBlocks.push(rsEncode(blk, ecPerBlock));
    }
    for (let i = 0; i < g2Blocks; i++) {
      const blk = codewords.slice(offset, offset + g2Len);
      offset += g2Len;
      dataBlocks.push(blk);
      ecBlocks.push(rsEncode(blk, ecPerBlock));
    }

    const interleaved = [];
    const maxDataLen = Math.max(g1Len, g2Len);
    for (let i = 0; i < maxDataLen; i++) {
      for (let b = 0; b < dataBlocks.length; b++) {
        if (i < dataBlocks[b].length) interleaved.push(dataBlocks[b][i]);
      }
    }
    for (let i = 0; i < ecPerBlock; i++) {
      for (let b = 0; b < ecBlocks.length; b++) {
        interleaved.push(ecBlocks[b][i]);
      }
    }
    return { ver, codewords: interleaved };
  }

  function bchFormatBits(ecBits, maskPattern) {
    const data = (ecBits << 3) | maskPattern;
    let rem = data << 10;
    const poly = 0x537;
    for (let i = 14; i >= 10; i--) {
      if ((rem >>> i) & 1) rem ^= poly << (i - 10);
    }
    return ((data << 10) | rem) ^ 0x5412;
  }

  function bchVersionBits(ver) {
    let rem = ver << 12;
    const poly = 0x1f25;
    for (let i = 17; i >= 12; i--) {
      if ((rem >>> i) & 1) rem ^= poly << (i - 12);
    }
    return (ver << 12) | rem;
  }

  function buildMatrix(ver, codewords) {
    const size = ver * 4 + 17;
    const mat = Array.from({ length: size }, () => new Uint8Array(size));
    const isFunc = Array.from({ length: size }, () => new Uint8Array(size));

    const setFunc = (r, c, dark) => {
      if (r < 0 || r >= size || c < 0 || c >= size) return;
      mat[r][c] = dark ? 1 : 0;
      isFunc[r][c] = 1;
    };

    // Finder patterns + separators
    const drawFinder = (tr, tc) => {
      for (let dr = -1; dr <= 7; dr++) {
        for (let dc = -1; dc <= 7; dc++) {
          const r = tr + dr;
          const c = tc + dc;
          if (r < 0 || r >= size || c < 0 || c >= size) continue;
          const inSep = dr === -1 || dr === 7 || dc === -1 || dc === 7;
          const dist = Math.max(Math.abs(dr - 3), Math.abs(dc - 3));
          setFunc(r, c, !inSep && dist !== 2);
        }
      }
    };
    drawFinder(0, 0);
    drawFinder(0, size - 7);
    drawFinder(size - 7, 0);

    // Timing patterns
    for (let i = 8; i < size - 8; i++) {
      setFunc(6, i, i % 2 === 0);
      setFunc(i, 6, i % 2 === 0);
    }

    // Alignment patterns
    const pos = ALIGN_POS[ver];
    for (let i = 0; i < pos.length; i++) {
      for (let j = 0; j < pos.length; j++) {
        const cr = pos[i];
        const cc = pos[j];
        if (isFunc[cr][cc]) continue;
        for (let dr = -2; dr <= 2; dr++) {
          for (let dc = -2; dc <= 2; dc++) {
            setFunc(cr + dr, cc + dc, Math.max(Math.abs(dr), Math.abs(dc)) !== 1);
          }
        }
      }
    }

    // Reserve format info + dark module
    for (let i = 0; i <= 8; i++) {
      if (i !== 6) {
        setFunc(8, i, false);
        setFunc(i, 8, false);
      }
    }
    for (let i = size - 8; i < size; i++) {
      setFunc(8, i, false);
      setFunc(i, 8, false);
    }
    setFunc(size - 8, 8, true);

    // Version info (V7+)
    if (ver >= 7) {
      const vbits = bchVersionBits(ver);
      for (let i = 0; i < 18; i++) {
        const bit = ((vbits >>> i) & 1) === 1;
        const a = Math.floor(i / 3);
        const b = size - 11 + (i % 3);
        setFunc(a, b, bit);
        setFunc(b, a, bit);
      }
    }

    // Place data bits (zigzag upward/downward)
    let bitIdx = 0;
    const totalBits = codewords.length * 8;
    let upward = true;
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let step = 0; step < size; step++) {
        const r = upward ? size - 1 - step : step;
        for (let dx = 0; dx < 2; dx++) {
          const c = right - dx;
          if (!isFunc[r][c]) {
            let dark = 0;
            if (bitIdx < totalBits) {
              dark = (codewords[bitIdx >>> 3] >>> (7 - (bitIdx & 7))) & 1;
              bitIdx++;
            }
            mat[r][c] = dark;
          }
        }
      }
      upward = !upward;
    }

    const maskCond = (m, r, c) => {
      switch (m) {
        case 0: return (r + c) % 2 === 0;
        case 1: return r % 2 === 0;
        case 2: return c % 3 === 0;
        case 3: return (r + c) % 3 === 0;
        case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
        case 5: return ((r * c) % 2) + ((r * c) % 3) === 0;
        case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0;
        case 7: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0;
        default: return false;
      }
    };

    const writeFormat = (grid, maskId) => {
      // ISO/IEC 18004: ECC Level M => 00，与 Project Nayuki 参考位序逐位对齐
      const fbits = bchFormatBits(0b00, maskId);
      // 副本 1：围绕左上角定位图形
      for (let i = 0; i <= 5; i++) grid[i][8] = (fbits >>> i) & 1;
      grid[7][8] = (fbits >>> 6) & 1;
      grid[8][8] = (fbits >>> 7) & 1;
      grid[8][7] = (fbits >>> 8) & 1;
      for (let i = 9; i < 15; i++) grid[8][14 - i] = (fbits >>> i) & 1;
      // 副本 2：右上角下方行（bit 0..7）+ 左下角右侧列（bit 8..14）
      for (let i = 0; i < 8; i++) grid[8][size - 1 - i] = (fbits >>> i) & 1;
      for (let i = 8; i < 15; i++) grid[size - 15 + i][8] = (fbits >>> i) & 1;
      grid[size - 8][8] = 1;
    };

    const penaltyScore = (grid) => {
      let score = 0;
      // Rule 1: runs of 5+
      for (let r = 0; r < size; r++) {
        let run = 1;
        for (let c = 1; c < size; c++) {
          if (grid[r][c] === grid[r][c - 1]) {
            run++;
            if (run === 5) score += 3;
            else if (run > 5) score += 1;
          } else run = 1;
        }
      }
      for (let c = 0; c < size; c++) {
        let run = 1;
        for (let r = 1; r < size; r++) {
          if (grid[r][c] === grid[r - 1][c]) {
            run++;
            if (run === 5) score += 3;
            else if (run > 5) score += 1;
          } else run = 1;
        }
      }
      // Rule 2: 2x2 blocks
      for (let r = 0; r < size - 1; r++) {
        for (let c = 0; c < size - 1; c++) {
          const v = grid[r][c];
          if (v === grid[r][c + 1] && v === grid[r + 1][c] && v === grid[r + 1][c + 1]) score += 3;
        }
      }
      // Rule 4: dark ratio balance
      let darkCount = 0;
      for (let r = 0; r < size; r++) {
        for (let c = 0; c < size; c++) darkCount += grid[r][c];
      }
      const pct = (darkCount * 100) / (size * size);
      score += Math.floor(Math.abs(pct - 50) / 5) * 10;
      return score;
    };

    let bestGrid = null;
    let bestScore = Infinity;
    for (let m = 0; m < 8; m++) {
      const candidate = mat.map((row) => new Uint8Array(row));
      for (let r = 0; r < size; r++) {
        for (let c = 0; c < size; c++) {
          if (!isFunc[r][c] && maskCond(m, r, c)) candidate[r][c] ^= 1;
        }
      }
      writeFormat(candidate, m);
      const sc = penaltyScore(candidate);
      if (sc < bestScore) {
        bestScore = sc;
        bestGrid = candidate;
      }
    }
    return { size, grid: bestGrid };
  }

  function renderQrSvg(text, quiet = 4) {
    const utf8 = new TextEncoder().encode(String(text || ""));
    const { ver, codewords } = encodeDataBytes(utf8);
    const { size, grid } = buildMatrix(ver, codewords);
    const total = size + quiet * 2;
    const parts = [];
    for (let r = 0; r < size; r++) {
      let c = 0;
      while (c < size) {
        if (!grid[r][c]) {
          c++;
          continue;
        }
        let run = 1;
        while (c + run < size && grid[r][c + run]) run++;
        parts.push(`M${c + quiet},${r + quiet}h${run}v1h-${run}z`);
        c += run;
      }
    }
    return (
      `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" shape-rendering="crispEdges" role="img" aria-label="QR Code">` +
      `<rect width="${total}" height="${total}" fill="#ffffff"/>` +
      `<path d="${parts.join("")}" fill="#0b0d12"/>` +
      `</svg>`
    );
  }

  global.AgyQR = { renderSvg: renderQrSvg };
})(window);
