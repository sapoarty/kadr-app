// iphone_bridge: reads a connected iPhone and copies files from it. It never changes anything on the phone.
// Protocol: JSON lines. Stdout: events. Stdin: {"cmd":"download","key":...,"dir":...,"name":...}.
import Foundation
import ImageCaptureCore

func emit(_ value: [String: Any]) {
    guard let data = try? JSONSerialization.data(withJSONObject: value) else { return }
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data([10]))
}

final class Bridge: NSObject, ICDeviceBrowserDelegate, ICCameraDeviceDelegate, ICCameraDeviceDownloadDelegate {
    let browser = ICDeviceBrowser()
    var camera: ICCameraDevice?
    var files: [String: ICCameraFile] = [:]
    let iso = ISO8601DateFormatter()

    override init() {
        super.init()
        browser.delegate = self
        browser.browsedDeviceTypeMask = ICDeviceTypeMask(rawValue: ICDeviceTypeMask.camera.rawValue | ICDeviceLocationTypeMask.local.rawValue)!
        browser.start()
    }

    func key(_ f: ICCameraFile) -> String {
        let when = f.creationDate.map { iso.string(from: $0) } ?? ""
        return "\(f.name ?? "")|\(f.fileSize)|\(when)"
    }

    func deviceBrowser(_ b: ICDeviceBrowser, didAdd device: ICDevice, moreComing: Bool) {
        guard let cam = device as? ICCameraDevice, cam.productKind == "iPhone" || cam.productKind == "iPad" else { return }
        camera = cam
        cam.delegate = self
        emit(["event": "connected", "uid": cam.uuidString ?? (cam.name ?? "iphone"), "name": cam.name ?? "iPhone", "kind": cam.productKind ?? "iPhone", "locked": cam.isAccessRestrictedAppleDevice])
        cam.requestOpenSession()
    }

    func deviceBrowser(_ b: ICDeviceBrowser, didRemove device: ICDevice, moreGoing: Bool) { gone(device) }
    func didRemove(_ device: ICDevice) { gone(device) }

    func gone(_ device: ICDevice) {
        guard device === camera else { return }
        camera = nil
        files = [:]
        emit(["event": "disconnected"])
    }

    func device(_ device: ICDevice, didOpenSessionWithError error: Error?) {
        if let error { emit(["event": "session_error", "text": error.localizedDescription]) }
    }
    func device(_ device: ICDevice, didCloseSessionWithError error: Error?) {}
    func cameraDeviceDidEnableAccessRestriction(_ d: ICDevice) { emit(["event": "locked"]) }
    func cameraDeviceDidRemoveAccessRestriction(_ d: ICDevice) {
        emit(["event": "unlocked"])
        if let cam = d as? ICCameraDevice, !cam.hasOpenSession { cam.requestOpenSession() }
    }

    func deviceDidBecomeReady(withCompleteContentCatalog c: ICCameraDevice) {
        var rows: [[String: Any]] = []
        files = [:]
        for case let f as ICCameraFile in c.mediaFiles ?? [] {
            let k = key(f)
            files[k] = f
            rows.append(["key": k, "name": f.name ?? "", "size": f.fileSize, "date": f.creationDate?.timeIntervalSince1970 ?? 0])
        }
        let canPhotos = (c.value(forKey: "iCloudPhotosEnabled") as? Bool) ?? false
        emit(["event": "catalog", "files": rows, "icloud": canPhotos])
    }

    func download(key: String, dir: String, name: String) {
        guard let f = files[key] else { emit(["event": "downloaded", "key": key, "ok": false, "error": "нет на устройстве"]); return }
        let options: [ICDownloadOption: Any] = [.downloadsDirectoryURL: URL(fileURLWithPath: dir, isDirectory: true), .saveAsFilename: name, .overwrite: false]
        f.requestDownload(options: options) { filename, error in
            emit(["event": "downloaded", "key": key, "ok": error == nil, "name": filename ?? name, "error": error?.localizedDescription ?? ""])
        }
    }

    func cameraDevice(_ c: ICCameraDevice, didAdd items: [ICCameraItem]) {}
    func cameraDevice(_ c: ICCameraDevice, didRemove items: [ICCameraItem]) {}
    func cameraDevice(_ c: ICCameraDevice, didReceiveThumbnail t: CGImage?, for i: ICCameraItem, error: Error?) {}
    func cameraDevice(_ c: ICCameraDevice, didReceiveMetadata m: [AnyHashable: Any]?, for i: ICCameraItem, error: Error?) {}
    func cameraDevice(_ c: ICCameraDevice, didRenameItems items: [ICCameraItem]) {}
    func cameraDeviceDidChangeCapability(_ c: ICCameraDevice) {}
    func cameraDevice(_ c: ICCameraDevice, didReceivePTPEvent e: Data) {}
    func deviceDidBecomeReady(_ c: ICCameraDevice) {}
}

let bridge = Bridge()
DispatchQueue.global().async {
    while let line = readLine() {
        guard let data = line.data(using: .utf8), let cmd = try? JSONSerialization.jsonObject(with: data) as? [String: String], cmd["cmd"] == "download" else { continue }
        DispatchQueue.main.async { bridge.download(key: cmd["key"] ?? "", dir: cmd["dir"] ?? "", name: cmd["name"] ?? "") }
    }
    exit(0)
}
RunLoop.main.run()
