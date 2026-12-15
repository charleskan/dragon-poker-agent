import AppKit

// One restrained two-card mark at every Finder size, including Retina.
let folder=URL(fileURLWithPath:CommandLine.arguments[1])
func draw(_ size:Int) -> Data {
    let rep=NSBitmapImageRep(bitmapDataPlanes:nil,pixelsWide:size,pixelsHigh:size,bitsPerSample:8,
                             samplesPerPixel:4,hasAlpha:true,isPlanar:false,colorSpaceName:.deviceRGB,
                             bytesPerRow:0,bitsPerPixel:0)!
    let ctx=NSGraphicsContext(bitmapImageRep:rep)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current=ctx
    let g=ctx.cgContext
    let scale=CGFloat(size)/1024
    g.scaleBy(x:scale,y:scale)
    func color(_ r:CGFloat,_ g:CGFloat,_ b:CGFloat)->NSColor {NSColor(srgbRed:r/255,green:g/255,blue:b/255,alpha:1)}
    func rounded(_ rect:CGRect,_ radius:CGFloat,_ a:NSColor,_ b:NSColor){
        NSGradient(starting:a,ending:b)!.draw(in:NSBezierPath(roundedRect:rect,xRadius:radius,yRadius:radius),angle:-65)
    }
    let navy=color(13,31,46)
    let base=CGRect(x:92,y:92,width:840,height:840)
    g.saveGState()
    g.setShadow(offset:CGSize(width:0,height:-16*scale),blur:22*scale,color:NSColor.black.withAlphaComponent(0.32).cgColor)
    navy.setFill()
    NSBezierPath(roundedRect:base,xRadius:190,yRadius:190).fill()
    g.restoreGState()
    rounded(base,190,color(44,64,89),color(9,16,29))
    g.saveGState()
    g.translateBy(x:433,y:482)
    g.rotate(by:0.29)
    let card=CGRect(x:-185,y:-265,width:370,height:530)
    rounded(card,54,color(58,184,180),color(37,103,123))
    g.restoreGState()
    g.translateBy(x:582,y:534)
    g.rotate(by:-0.22)
    navy.setStroke()
    let edge=NSBezierPath(roundedRect:card,xRadius:54,yRadius:54)
    edge.lineWidth=54
    edge.stroke()
    rounded(card,54,color(151,251,211),color(48,216,196))
    let diamond=NSBezierPath()
    diamond.move(to:CGPoint(x:0,y:166))
    diamond.curve(to:CGPoint(x:123,y:0),controlPoint1:CGPoint(x:30,y:81),controlPoint2:CGPoint(x:52,y:52))
    diamond.curve(to:CGPoint(x:0,y:-166),controlPoint1:CGPoint(x:50,y:-52),controlPoint2:CGPoint(x:23,y:-97))
    diamond.curve(to:CGPoint(x:-123,y:0),controlPoint1:CGPoint(x:-23,y:-97),controlPoint2:CGPoint(x:-50,y:-52))
    diamond.curve(to:CGPoint(x:0,y:166),controlPoint1:CGPoint(x:-52,y:52),controlPoint2:CGPoint(x:-30,y:81))
    navy.setFill()
    diamond.fill()
    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using:.png,properties:[:])!
}
for n in [16,32,128,256,512] {
    for factor in [1,2] {
        let suffix=factor==2 ? "@2x" : ""
        let name="icon_\(n)x\(n)\(suffix).png"
        try draw(n*factor).write(to:folder.appendingPathComponent(name))
    }
}
