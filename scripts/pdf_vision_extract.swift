import Foundation
import PDFKit
import Vision
import AppKit

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: swift pdf_vision_extract.swift <pdf_path> [--ocr] [--force-ocr] [--scale N]\n", stderr)
    exit(2)
}

let pdfPath = CommandLine.arguments[1]
let forceOCR = CommandLine.arguments.contains("--force-ocr")
let enableOCR = forceOCR || CommandLine.arguments.contains("--ocr")
let scaleIndex = CommandLine.arguments.firstIndex(of: "--scale").map { $0 + 1 }
let renderScale = CGFloat(scaleIndex.flatMap { $0 < CommandLine.arguments.count ? Double(CommandLine.arguments[$0]) : nil } ?? 2.0)
let url = URL(fileURLWithPath: pdfPath)

guard let doc = PDFDocument(url: url) else {
    fputs("Failed to open PDF: \(pdfPath)\n", stderr)
    exit(1)
}

/// 여백에 따로 인쇄된 조항 번호가 "2.3 2.4 Evading, …"처럼 한 줄로 뭉친 쪽은 글자 위치로 번호를 제 줄 앞에 붙입니다.
func alignNumbers(_ page: PDFPage, _ text: String) -> String {
    guard text.range(of: #"(?m)^ *\d+(\.\d+)+ +\d+(\.\d+)+( |$)"#, options: .regularExpression) != nil,
          let all = page.selection(for: page.bounds(for: .cropBox)) else { return text }
    var lines: [(text: String, box: CGRect)] = all.selectionsByLine().compactMap {
        let t = ($0.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? nil : (t, $0.bounds(for: page))
    }
    for i in lines.indices where lines[i].text.range(of: #"^\d+(\.\d+)+\.?$"#, options: .regularExpression) != nil {
        let num = lines[i].box
        let row = lines.indices.filter { $0 != i && abs(lines[$0].box.minY - num.minY) < 4 && lines[$0].box.minX >= num.maxX - 1 }
        if let j = row.min(by: { lines[$0].box.minX < lines[$1].box.minX }) {
            lines[j].text = lines[i].text + " " + lines[j].text
            lines[i].text = ""
        }
    }
    return lines.map(\.text).filter { !$0.isEmpty }.joined(separator: "\n")
}

func ocrPage(_ page: PDFPage) -> String {
    let cropBox = page.bounds(for: .cropBox)
    let rot = ((page.rotation % 360) + 360) % 360
    let isRotated90 = (rot == 90 || rot == 270)
    let outW = isRotated90 ? cropBox.height : cropBox.width
    let outH = isRotated90 ? cropBox.width : cropBox.height
    let scale = renderScale
    let width = max(1, Int(ceil(outW * scale)))
    let height = max(1, Int(ceil(outH * scale)))

    guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB),
          let ctx = CGContext(
              data: nil,
              width: width,
              height: height,
              bitsPerComponent: 8,
              bytesPerRow: 0,
              space: colorSpace,
              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
          ) else {
        return ""
    }

    ctx.setFillColor(NSColor.white.cgColor)
    ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
    ctx.scaleBy(x: scale, y: scale)
    page.draw(with: .cropBox, to: ctx)

    guard let cgImage = ctx.makeImage() else {
        return ""
    }

    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ko-KR", "en-US"]
    request.usesLanguageCorrection = true

    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        fputs("Vision OCR error: \(error)\n", stderr)
        return ""
    }

    guard let observations = request.results else { return "" }
    // Vision boundingBox origin is bottom-left; sort top-to-bottom, then left-to-right.
    // 한 장에 두 쪽을 나란히 담은 가로 문서는 왼쪽 쪽을 끝까지 읽은 뒤 오른쪽을 읽는다 (가운데를 가로지르는 줄이 거의 없을 때만).
    let crossing = observations.filter { $0.boundingBox.minX < 0.49 && $0.boundingBox.maxX > 0.51 }.count
    let isSpread = outW > outH * 1.2 && crossing * 20 <= observations.count
    let sorted = observations.sorted { a, b in
        if isSpread {
            let aRight = a.boundingBox.midX > 0.5
            let bRight = b.boundingBox.midX > 0.5
            if aRight != bRight { return bRight }
        }
        let ay = a.boundingBox.midY
        let by = b.boundingBox.midY
        if abs(ay - by) > 0.012 {
            return ay > by
        }
        return a.boundingBox.minX < b.boundingBox.minX
    }

    var lines: [String] = []
    for obs in sorted {
        if let candidate = obs.topCandidates(1).first {
            let txt = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if !txt.isEmpty {
                lines.append(txt)
            }
        }
    }
    return lines.joined(separator: "\n")
}

for i in 0..<doc.pageCount {
    guard let page = doc.page(at: i) else { continue }
    let nativeText = alignNumbers(page, (page.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines))
    let compactCount = nativeText.replacingOccurrences(of: "\\s+", with: "", options: .regularExpression).count
    if !forceOCR && (compactCount >= 15 || !enableOCR) {
        if !nativeText.isEmpty {
            print(nativeText)
        }
    } else {
        let ocrText = ocrPage(page)
        if !ocrText.isEmpty {
            print(ocrText)
        }
    }
}
