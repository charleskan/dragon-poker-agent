// Private on-device recognition. The parent supplies only the chosen game
// menu (a PNG on stdin). No images, preferences or requests are persisted.
import Foundation
import Vision

struct TextLine: Codable {
    let x, y, w, h: Int
    let text: String
    let confidence: Float
}
let bytes=FileHandle.standardInput.readDataToEndOfFile()
guard bytes.count < 6_000_000 else {exit(2)}
let request=VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.recognitionLanguages=CommandLine.arguments.contains("--digits") ? ["en-US"] : ["ja-JP","en-US"]
request.usesLanguageCorrection=false
request.minimumTextHeight=0.007
do {
    try VNImageRequestHandler(data:bytes,options:[:]).perform([request])
    let rows=(request.results ?? []).compactMap { item -> TextLine? in
        guard let best=item.topCandidates(1).first else {return nil}
        let b=item.boundingBox
        return TextLine(x:Int(b.minX*540),y:Int((1-b.maxY)*1200),
                        w:Int(b.width*540),h:Int(b.height*1200),
                        text:best.string,confidence:best.confidence)
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(rows))
} catch {
    exit(1)
}
