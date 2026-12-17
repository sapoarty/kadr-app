// Оценка композиции нейросетью SAMP-Net (Core ML). Кроме снимка ей нужна карта заметности,
// посчитанная так же, как при обучении, поэтому расчёт повторяет код авторов на OpenCV.
import Foundation
import CoreML
import CoreGraphics

struct Plane {
    var v: [Double]
    let w: Int, h: Int
    init(_ w: Int, _ h: Int) { self.w = w; self.h = h; v = [Double](repeating: 0, count: w * h) }
    subscript(x: Int, y: Int) -> Double {
        get { v[y * w + x] }
        set { v[y * w + x] = newValue }
    }
}

/// Уменьшение усреднением по площади, как INTER_AREA.
private func areaResize(_ src: Plane, _ w: Int, _ h: Int) -> Plane {
    func weights(_ from: Int, _ to: Int) -> [[(Int, Double)]] {
        let scale = Double(from) / Double(to)
        return (0..<to).map { i in
            let a = Double(i) * scale, b = Double(i + 1) * scale
            return (Int(a)..<min(from, Int(b.rounded(.up)))).map { ($0, (min(b, Double($0 + 1)) - max(a, Double($0))) / scale) }
        }
    }
    let xs = weights(src.w, w), ys = weights(src.h, h)
    var out = Plane(w, h)
    for y in 0..<h {
        for x in 0..<w {
            var sum = 0.0
            for (j, wy) in ys[y] { for (i, wx) in xs[x] { sum += src[i, j] * wx * wy } }
            out[x, y] = sum.rounded()
        }
    }
    return out
}

/// Свёртка по строкам и столбцам с отражением на краях без повтора крайней точки.
private func blur(_ src: Plane, _ kernel: [Double]) -> Plane {
    let r = kernel.count / 2
    func mirror(_ i: Int, _ n: Int) -> Int { i < 0 ? -i : (i >= n ? 2 * n - 2 - i : i) }
    var mid = Plane(src.w, src.h), out = Plane(src.w, src.h)
    for y in 0..<src.h { for x in 0..<src.w { var s = 0.0; for k in -r...r { s += src[mirror(x + k, src.w), y] * kernel[k + r] }; mid[x, y] = s } }
    for y in 0..<src.h { for x in 0..<src.w { var s = 0.0; for k in -r...r { s += mid[x, mirror(y + k, src.h)] * kernel[k + r] }; out[x, y] = s } }
    return out
}

/// Двумерное преобразование Фурье по строкам и столбцам. Карта маленькая, быстрый алгоритм не нужен.
private func fourier(_ re: inout Plane, _ im: inout Plane, inverse: Bool) {
    let sign = inverse ? 1.0 : -1.0
    for rows in [true, false] {
        let n = rows ? re.w : re.h, lines = rows ? re.h : re.w
        let cosT = (0..<n).map { cos(2 * Double.pi * Double($0) / Double(n)) }
        let sinT = (0..<n).map { sign * sin(2 * Double.pi * Double($0) / Double(n)) }
        var lr = [Double](repeating: 0, count: n), li = lr
        for line in 0..<lines {
            for i in 0..<n {
                let at = rows ? line * re.w + i : i * re.w + line
                lr[i] = re.v[at]; li[i] = im.v[at]
            }
            for k in 0..<n {
                var a = 0.0, b = 0.0, t = 0
                for i in 0..<n {
                    a += lr[i] * cosT[t] - li[i] * sinT[t]
                    b += lr[i] * sinT[t] + li[i] * cosT[t]
                    t += k; if t >= n { t -= n }
                }
                let at = rows ? line * re.w + k : k * re.w + line
                re.v[at] = inverse ? a / Double(n) : a
                im.v[at] = inverse ? b / Double(n) : b
            }
        }
    }
}

/// Карта заметности по спектральному остатку, 224 на 224.
private func spectralSaliency(_ gray: Plane) -> [Float] {
    let small = areaResize(gray, max(1, gray.w / 6), max(1, gray.h / 6))
    var re = small, im = Plane(small.w, small.h)
    fourier(&re, &im, inverse: false)
    var amplitude = Plane(small.w, small.h), phase = amplitude
    for i in re.v.indices { amplitude.v[i] = log(hypot(re.v[i], im.v[i]) + 0.000001); phase.v[i] = atan2(im.v[i], re.v[i]) }
    let average = blur(amplitude, [1.0 / 3, 1.0 / 3, 1.0 / 3])
    for i in re.v.indices { let m = exp(amplitude.v[i] - average.v[i]); re.v[i] = m * cos(phase.v[i]); im.v[i] = m * sin(phase.v[i]) }
    fourier(&re, &im, inverse: true)
    for i in re.v.indices { re.v[i] = re.v[i] * re.v[i] + im.v[i] * im.v[i] }
    var gauss = (-4...4).map { exp(-Double($0 * $0) / (2 * 2.5 * 2.5)) }
    let total = gauss.reduce(0, +); gauss = gauss.map { $0 / total }
    let soft = blur(re, gauss)
    let side = 224
    var map = [Double](repeating: 0, count: side * side)
    for y in 0..<side {
        let fy = max(0, min(Double(soft.h - 1), (Double(y) + 0.5) * Double(soft.h) / Double(side) - 0.5))
        let y0 = Int(fy), y1 = min(soft.h - 1, y0 + 1), ty = fy - Double(y0)
        for x in 0..<side {
            let fx = max(0, min(Double(soft.w - 1), (Double(x) + 0.5) * Double(soft.w) / Double(side) - 0.5))
            let x0 = Int(fx), x1 = min(soft.w - 1, x0 + 1), tx = fx - Double(x0)
            map[y * side + x] = (soft[x0, y0] * (1 - tx) + soft[x1, y0] * tx) * (1 - ty) + (soft[x0, y1] * (1 - tx) + soft[x1, y1] * tx) * ty
        }
    }
    let sorted = map.sorted()
    let at = 0.95 * Double(sorted.count - 1), low = Int(at)
    let threshold = sorted[low] + (sorted[min(sorted.count - 1, low + 1)] - sorted[low]) * (at - Double(low))
    if threshold > 0 {
        map = map.map { min($0, threshold) }
        let floor = map.min() ?? 0
        map = map.map { ($0 - floor) / threshold }
    }
    return map.map { Float($0) }
}

private func rgba(_ image: CGImage, _ w: Int, _ h: Int) -> [UInt8]? {
    var px = [UInt8](repeating: 0, count: w * h * 4)
    let ok: Bool = px.withUnsafeMutableBytes { buf in
        guard let space = CGColorSpace(name: CGColorSpace.sRGB),
              let c = CGContext(data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w * 4,
                                space: space, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { return false }
        c.interpolationQuality = .high
        c.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
        return true
    }
    return ok ? px : nil
}

struct CompositionModel {
    let model: MLModel

    /// nil, если модели нет: анализатор работает и без неё.
    init?(_ url: URL) {
        // На процессоре эта сеть считается за миллисекунды, на видеокарте в десятки раз дольше: так показал замер.
        let config = MLModelConfiguration()
        config.computeUnits = .cpuOnly
        guard FileManager.default.fileExists(atPath: url.path), let model = try? MLModel(contentsOf: url, configuration: config) else { return nil }
        self.model = model
    }

    /// Балл композиции от 1 до 5.
    func score(_ image: CGImage) -> Double? {
        // Модель училась на снимках около 640 точек по длинной стороне: от размера зависит карта заметности.
        let k = min(1.0, 640.0 / Double(max(image.width, image.height)))
        let w = max(6, Int((Double(image.width) * k).rounded())), h = max(6, Int((Double(image.height) * k).rounded()))
        let side = 224
        guard let full = rgba(image, w, h), let small = rgba(image, side, side),
              let picture = try? MLMultiArray(shape: [1, 3, 224, 224], dataType: .float32),
              let saliency = try? MLMultiArray(shape: [1, 1, 224, 224], dataType: .float32) else { return nil }
        var gray = Plane(w, h)
        for i in 0..<(w * h) { gray.v[i] = (0.299 * Double(full[4 * i]) + 0.587 * Double(full[4 * i + 1]) + 0.114 * Double(full[4 * i + 2])).rounded() }
        let pic = picture.dataPointer.bindMemory(to: Float32.self, capacity: 3 * side * side)
        for i in 0..<(side * side) { for c in 0..<3 { pic[c * side * side + i] = Float(small[4 * i + c]) / 255 } }
        let sal = saliency.dataPointer.bindMemory(to: Float32.self, capacity: side * side)
        for (i, v) in spectralSaliency(gray).enumerated() { sal[i] = v }
        guard let input = try? MLDictionaryFeatureProvider(dictionary: ["image": picture, "saliency": saliency]),
              let out = try? model.prediction(from: input),
              let value = out.featureValue(for: "score")?.multiArrayValue else { return nil }
        let score = value[0].doubleValue
        return score.isFinite ? score : nil
    }
}
