// phototriage: analyzes image files in a folder. Source files are opened read-only.
import Foundation
import Vision
import CoreImage
import CoreGraphics
import ImageIO
import UniformTypeIdentifiers

let args = CommandLine.arguments
func argValue(_ name: String, _ fallback: String) -> String {
    if let i = args.firstIndex(of: name), i + 1 < args.count { return args[i + 1] }
    return fallback
}
let inDir = URL(fileURLWithPath: argValue("--in", "input")).standardizedFileURL
let outDir = URL(fileURLWithPath: argValue("--out", "out")).standardizedFileURL
let photoLimit = Int(argValue("--photos", "1000")) ?? 1000
let shotLimit = Int(argValue("--screens", "150")) ?? 150
let appendMode = args.contains("--append")
let startIndex = Int(argValue("--start-index", "0")) ?? 0
let thumbsDir = outDir.appendingPathComponent("thumbs")
let largeDir = outDir.appendingPathComponent("large")
let largeSide = 2400
// Нейросеть композиции необязательна: без файла модели её оценки просто нет.
let binaryDir = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath().deletingLastPathComponent()
let compositionPath = argValue("--composition", binaryDir.appendingPathComponent("models/composition.mlmodelc").path)
let compositionModel = CompositionModel(URL(fileURLWithPath: compositionPath))

if outDir.path.hasPrefix(inDir.path + "/") { print("Папка результатов не должна лежать внутри исходной"); exit(2) }

let imageExtensions: Set<String> = ["heic", "heif", "jpg", "jpeg", "png", "tif", "tiff", "dng", "webp", "gif", "bmp"]

struct Item {
    let url: URL
    let relative: String
    let date: Double
    let dateSource: String
    let isShot: Bool
    let shotReason: String?
    let width: Int
    let height: Int
    let lat: Double?
    let lon: Double?
    let make: String?
    let model: String?
    let software: String?
    let fileSize: Int
    let roll: Double?
}

let exifDate: DateFormatter = {
    let f = DateFormatter()
    f.locale = Locale(identifier: "en_US_POSIX")
    f.dateFormat = "yyyy:MM:dd HH:mm:ss"
    return f
}()

func screenshotReason(relative: String, ext: String, exif: [String: Any], tiff: [String: Any]) -> String? {
    let lower = relative.lowercased()
    let folders = lower.split(separator: "/").dropLast().map(String.init)
    if folders.contains(where: { ["screens", "screenshots", "скрины", "скриншоты"].contains($0) }) { return "folder" }
    if let c = exif[kCGImagePropertyExifUserComment as String] as? String, c.lowercased().contains("screenshot") { return "exif" }
    let name = (lower as NSString).lastPathComponent
    if ["screenshot", "screen shot", "снимок экрана", "скриншот"].contains(where: { name.contains($0) }) { return "filename" }
    if ext == "png" && tiff[kCGImagePropertyTIFFMake as String] == nil { return "png_no_camera" }
    return nil
}

/// Наклон кадра в градусах по датчику iPhone. Это замер, а не догадка по картинке, но только когда ему можно верить:
/// камера смотрит не круто вверх или вниз, телефон не ускоряется и не едет.
func sensorRoll(_ apple: [String: Any], _ gps: [String: Any]) -> Double? {
    guard let a = (apple["8"] as? [NSNumber])?.map({ $0.doubleValue }), a.count == 3 else { return nil }
    let g = (a[0] * a[0] + a[1] * a[1] + a[2] * a[2]).squareRoot()
    guard abs(g - 1) <= 0.03, abs(a[2]) / g <= 0.35 else { return nil }
    if let speed = gps[kCGImagePropertyGPSSpeed as String] as? Double, speed > 3 { return nil }
    // Отклонение от ближайшего прямого угла не зависит от того, держали телефон вертикально или боком.
    var angle = (atan2(a[0], a[1]) * 180 / .pi).truncatingRemainder(dividingBy: 90)
    if angle >= 45 { angle -= 90 }
    if angle < -45 { angle += 90 }
    return angle
}

func readItem(_ url: URL) -> Item? {
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let props = CGImageSourceCopyPropertiesAtIndex(src, 0, nil) as? [String: Any] else { return nil }
    let exif = props[kCGImagePropertyExifDictionary as String] as? [String: Any] ?? [:]
    let tiff = props[kCGImagePropertyTIFFDictionary as String] as? [String: Any] ?? [:]
    let gps = props[kCGImagePropertyGPSDictionary as String] as? [String: Any] ?? [:]
    let relative = String(url.standardizedFileURL.path.dropFirst(inDir.path.count + 1))
    var date = 0.0, source = "file"
    if let s = (exif[kCGImagePropertyExifDateTimeOriginal as String] ?? tiff[kCGImagePropertyTIFFDateTime as String]) as? String,
       let d = exifDate.date(from: s) {
        date = d.timeIntervalSince1970; source = "exif"
    } else if let d = (try? url.resourceValues(forKeys: [.creationDateKey]))?.creationDate {
        date = d.timeIntervalSince1970
    }
    var lat = gps[kCGImagePropertyGPSLatitude as String] as? Double
    var lon = gps[kCGImagePropertyGPSLongitude as String] as? Double
    if (gps[kCGImagePropertyGPSLatitudeRef as String] as? String) == "S", let v = lat { lat = -v }
    if (gps[kCGImagePropertyGPSLongitudeRef as String] as? String) == "W", let v = lon { lon = -v }
    let reason = screenshotReason(relative: relative, ext: url.pathExtension.lowercased(), exif: exif, tiff: tiff)
    return Item(url: url, relative: relative, date: date, dateSource: source, isShot: reason != nil, shotReason: reason,
                width: props[kCGImagePropertyPixelWidth as String] as? Int ?? 0,
                height: props[kCGImagePropertyPixelHeight as String] as? Int ?? 0, lat: lat, lon: lon,
                make: tiff[kCGImagePropertyTIFFMake as String] as? String,
                model: tiff[kCGImagePropertyTIFFModel as String] as? String,
                software: tiff[kCGImagePropertyTIFFSoftware as String] as? String,
                fileSize: (try? url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0,
                roll: sensorRoll(props[kCGImagePropertyMakerAppleDictionary as String] as? [String: Any] ?? [:], gps))
}

func loadImage(_ url: URL, side: Int) -> CGImage? {
    guard let src = CGImageSourceCreateWithURL(url as CFURL, [kCGImageSourceShouldCache: false] as CFDictionary) else { return nil }
    return CGImageSourceCreateThumbnailAtIndex(src, 0, [
        kCGImageSourceCreateThumbnailFromImageAlways: true,
        kCGImageSourceCreateThumbnailWithTransform: true,
        kCGImageSourceThumbnailMaxPixelSize: side
    ] as CFDictionary)
}

func aestheticsRequest() -> VNRequest? {
    // The installed SDK predates this API, so it is resolved at runtime.
    guard let cls = NSClassFromString("VNCalculateImageAestheticsScoresRequest") as? NSObject.Type else { return nil }
    return cls.init() as? VNRequest
}

let blinkDetector = CIDetector(ofType: CIDetectorTypeFace, context: nil, options: [CIDetectorAccuracy: CIDetectorAccuracyHigh])
/// Лица уже этой доли кадра слишком мелкие, чтобы судить о глазах.
let minFaceWidth: CGFloat = 0.08

/// Рамка в долях кадра, начало в левом нижнем углу, как у Vision.
func boxArray(_ b: CGRect) -> [Double] {
    [b.minX, b.minY, b.width, b.height].map { (Double($0) * 10000).rounded() / 10000 }
}

/// Высота контура глаза относительно ширины. Ширина берётся по самым дальним точкам, поэтому наклон головы не мешает.
func eyeOpenness(_ region: VNFaceLandmarkRegion2D, _ size: CGSize) -> Double? {
    let points = region.pointsInImage(imageSize: size)
    var from = CGPoint.zero, to = CGPoint.zero, width: CGFloat = 0
    for a in points {
        for b in points where hypot(a.x - b.x, a.y - b.y) > width { width = hypot(a.x - b.x, a.y - b.y); from = a; to = b }
    }
    guard width > 0 else { return nil }
    let nx = -(to.y - from.y) / width, ny = (to.x - from.x) / width
    let across = points.map { ($0.x - from.x) * nx + ($0.y - from.y) * ny }
    return Double((across.max()! - across.min()!) / width)
}

/// Крупные лица: рамка, открытость глаз по контуру, а также моргание и улыбка по второму детектору.
func faceDetails(_ observations: [VNFaceObservation], _ poses: [VNFaceObservation], _ image: CGImage) -> [[String: Any]] {
    let size = CGSize(width: image.width, height: image.height)
    let large = observations.filter { $0.boundingBox.width >= minFaceWidth }
    if large.isEmpty { return [] }
    let second = blinkDetector?.features(in: CIImage(cgImage: image), options: [CIDetectorSmile: true, CIDetectorEyeBlink: true]) as? [CIFaceFeature] ?? []
    return large.map { face in
        var row: [String: Any] = ["box": boxArray(face.boundingBox)]
        if let marks = face.landmarks, let left = marks.leftEye, let right = marks.rightEye,
           let a = eyeOpenness(left, size), let b = eyeOpenness(right, size) { row["eyes"] = max(a, b) }
        // Наклон головы вперёд отличает опущенный взгляд от закрытых глаз.
        let center = CGPoint(x: face.boundingBox.midX, y: face.boundingBox.midY)
        if let pitch = poses.first(where: { $0.boundingBox.contains(center) })?.pitch { row["pitch"] = pitch.doubleValue }
        let rect = VNImageRectForNormalizedRect(face.boundingBox, image.width, image.height)
        if let match = second.first(where: { rect.contains(CGPoint(x: $0.bounds.midX, y: $0.bounds.midY)) }) {
            row["blink"] = match.leftEyeClosed && match.rightEyeClosed
            row["smile"] = match.hasSmile
        }
        return row
    }
}

/// Яркость и резкость внутри рамки по той же серой копии, что и для всего кадра.
func regionStats(_ px: [UInt8], _ w: Int, _ h: Int, _ box: CGRect) -> (sharp: Double, mean: Double)? {
    let x0 = max(1, Int(box.minX * CGFloat(w))), x1 = min(w - 1, Int(box.maxX * CGFloat(w)))
    let y0 = max(1, Int((1 - box.maxY) * CGFloat(h))), y1 = min(h - 1, Int((1 - box.minY) * CGFloat(h)))
    guard x1 - x0 >= 8, y1 - y0 >= 8 else { return nil }
    var sum = 0.0, lapSum = 0.0, lapSq = 0.0, n = 0.0
    for y in y0..<y1 {
        for x in x0..<x1 {
            let i = y * w + x
            let l = Double(px[i - w]) + Double(px[i + w]) + Double(px[i - 1]) + Double(px[i + 1]) - 4 * Double(px[i])
            sum += Double(px[i]); lapSum += l; lapSq += l * l; n += 1
        }
    }
    let mean = lapSum / n
    return (lapSq / n - mean * mean, sum / n)
}

func exposureAndSharpness(_ image: CGImage) -> (sharp: Double, mean: Double, dark: Double, bright: Double, clipHigh: Double, gray: [UInt8], w: Int, h: Int) {
    let w = 512, h = max(1, 512 * image.height / max(image.width, 1))
    var px = [UInt8](repeating: 0, count: w * h)
    let ok: Bool = px.withUnsafeMutableBytes { buf in
        guard let c = CGContext(data: buf.baseAddress, width: w, height: h, bitsPerComponent: 8, bytesPerRow: w,
                                space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue) else { return false }
        c.interpolationQuality = .medium
        c.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
        return true
    }
    guard ok, h > 2 else { return (0, 0, 0, 0, 0, [], 0, 0) }
    var sum = 0.0, dark = 0, bright = 0
    var histogram = [Int](repeating: 0, count: 256)
    for v in px { sum += Double(v); if v < 16 { dark += 1 }; if v > 240 { bright += 1 }; histogram[Int(v)] += 1 }
    let clipHigh = histogram[252...255].reduce(0, +)
    var lapSum = 0.0, lapSq = 0.0, n = 0.0
    for y in 1..<(h - 1) {
        for x in 1..<(w - 1) {
            let i = y * w + x
            let l = Double(px[i - w]) + Double(px[i + w]) + Double(px[i - 1]) + Double(px[i + 1]) - 4 * Double(px[i])
            lapSum += l; lapSq += l * l; n += 1
        }
    }
    let mean = lapSum / n
    let total = Double(w * h)
    return (lapSq / n - mean * mean, sum / total, Double(dark) / total, Double(bright) / total,
            Double(clipHigh) / total, px, w, h)
}

func saveThumb(_ image: CGImage, _ url: URL) {
    guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.jpeg.identifier as CFString, 1, nil) else { return }
    CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: 0.72] as CFDictionary)
    CGImageDestinationFinalize(dest)
}

func analyze(_ item: Item, index: Int) -> [String: Any]? {
    guard let cg = loadImage(item.url, side: item.isShot ? 1600 : 1024) else { return nil }
    let name = String(format: "%05d.jpg", index)
    saveThumb(cg, thumbsDir.appendingPathComponent(name))
    if let large = loadImage(item.url, side: largeSide) { saveThumb(large, largeDir.appendingPathComponent(name)) }

    let handler = VNImageRequestHandler(cgImage: cg, options: [:])
    let feature = VNGenerateImageFeaturePrintRequest()
    let faces = VNDetectFaceCaptureQualityRequest()
    let aesth = aestheticsRequest()
    let text = VNRecognizeTextRequest()
    text.recognitionLevel = .accurate
    text.usesLanguageCorrection = true
    text.recognitionLanguages = ["ru-RU", "en-US"]
    let classify = VNClassifyImageRequest()
    var reqs: [VNRequest] = [feature, faces, classify, text]
    if let aesth { reqs.append(aesth) }
    do { try handler.perform(reqs) } catch { return nil }
    // Дополнительные оценки идут отдельно: сбой в них не должен отменять разбор снимка.
    let saliency = VNGenerateAttentionBasedSaliencyImageRequest()
    let landmarks = VNDetectFaceLandmarksRequest()
    let pose = VNDetectFaceRectanglesRequest()
    pose.revision = VNDetectFaceRectanglesRequestRevision3
    if !item.isShot {
        for request in [saliency, landmarks, pose] as [VNRequest] { try? handler.perform([request]) }
    }

    var row: [String: Any] = [
        "id": item.relative, "filename": item.relative, "thumb": "thumbs/" + name, "large": "large/" + name, "screenshot": item.isShot,
        "date": item.date, "date_source": item.dateSource, "width": item.width, "height": item.height
    ]
    if let r = item.shotReason { row["screenshot_reason"] = r }
    if let v = item.lat { row["lat"] = v }
    if let v = item.lon { row["lon"] = v }
    if let v = item.make { row["make"] = v }
    if let v = item.model { row["model"] = v }
    if let v = item.software { row["software"] = v }
    row["file_size"] = item.fileSize
    if let a = aesth?.results?.first as? NSObject {
        row["aesthetics"] = (a.value(forKey: "overallScore") as? NSNumber)?.doubleValue
        row["utility"] = (a.value(forKey: "isUtility") as? NSNumber)?.boolValue
    }
    row["faces"] = (faces.results ?? []).compactMap { $0.faceCaptureQuality.map { Double($0) } }
    if let fp = feature.results?.first { row["feature"] = fp.data.base64EncodedString(); row["feature_type"] = fp.elementType.rawValue }
    let e = exposureAndSharpness(cg)
    row["sharpness"] = e.sharp; row["mean_luma"] = e.mean; row["dark"] = e.dark; row["bright"] = e.bright
    if !item.isShot {
        row["clip_high"] = e.clipHigh
        let details = faceDetails(landmarks.results ?? [], pose.results ?? [], cg)
        row["face_details"] = details
        if let v = item.roll { row["roll"] = v }
        if let v = compositionModel?.score(cg) { row["composition_model"] = (v * 1000).rounded() / 1000 }
        let mainObject = saliency.results?.first?.salientObjects?.max(by: { $0.boundingBox.width * $0.boundingBox.height < $1.boundingBox.width * $1.boundingBox.height })?.boundingBox
        if let box = mainObject { row["subject"] = boxArray(box) }
        // Главное в кадре с людьми это самое крупное лицо, без людей самый заметный объект.
        let largest = (landmarks.results ?? []).filter { $0.boundingBox.width >= minFaceWidth }.max(by: { $0.boundingBox.width < $1.boundingBox.width })?.boundingBox
        if let box = largest ?? mainObject, let s = regionStats(e.gray, e.w, e.h, box) {
            row["subject_sharpness"] = s.sharp
            if largest != nil { row["face_luma"] = s.mean }
        }
    }
    row["text"] = (text.results ?? []).compactMap { $0.topCandidates(1).first?.string }.joined(separator: "\n")
    row["text_lines"] = text.results?.count ?? 0
    row["text_area"] = (text.results ?? []).reduce(0.0) { $0 + Double($1.boundingBox.width * $1.boundingBox.height) }
    row["labels"] = (classify.results ?? []).filter { $0.confidence >= 0.1 }.prefix(25).map { [$0.identifier, Double($0.confidence)] as [Any] }
    return row
}

var isDir: ObjCBool = false
guard FileManager.default.fileExists(atPath: inDir.path, isDirectory: &isDir), isDir.boolValue else {
    print("Нет папки: \(inDir.path)"); exit(2)
}
try? FileManager.default.createDirectory(at: thumbsDir, withIntermediateDirectories: true)
try? FileManager.default.createDirectory(at: largeDir, withIntermediateDirectories: true)

var items: [Item] = []
var unreadable = 0, otherFiles = 0
let walker = FileManager.default.enumerator(at: inDir, includingPropertiesForKeys: [.isRegularFileKey],
                                            options: [.skipsHiddenFiles, .skipsPackageDescendants])
while let url = walker?.nextObject() as? URL {
    guard (try? url.resourceValues(forKeys: [.isRegularFileKey]))?.isRegularFile == true else { continue }
    guard imageExtensions.contains(url.pathExtension.lowercased()) else { otherFiles += 1; continue }
    if let item = readItem(url) { items.append(item) } else { unreadable += 1 }
}
if items.isEmpty { print("В папке нет изображений: \(inDir.path)"); exit(2) }

items.sort { $0.date > $1.date }
let jobs = Array(items.filter { !$0.isShot }.prefix(photoLimit)) + Array(items.filter { $0.isShot }.prefix(shotLimit))
let outURL = outDir.appendingPathComponent("results.jsonl")
if !appendMode || !FileManager.default.fileExists(atPath: outURL.path) {
    FileManager.default.createFile(atPath: outURL.path, contents: nil, attributes: [.posixPermissions: 0o600])
}
guard let out = try? FileHandle(forWritingTo: outURL) else { print("Не удалось записать результаты"); exit(4) }
if appendMode { out.seekToEndOfFile() }
var failed = 0
for (i, job) in jobs.enumerated() {
    autoreleasepool {
        if let row = analyze(job, index: startIndex + i), let data = try? JSONSerialization.data(withJSONObject: row) {
            out.write(data); out.write(Data([10]))
        } else { failed += 1 }
    }
    if i % 25 == 0 { print("\(i)/\(jobs.count)"); fflush(stdout) }
}
try? out.close()
print("Готово: найдено \(items.count), обработано \(jobs.count - failed), ошибок \(failed + unreadable), других файлов \(otherFiles)")
