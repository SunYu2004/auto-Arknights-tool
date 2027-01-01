//! C interface for one capture thread. Image data never crosses into Python
//! during live capture. Offline BGRA input shares the exact same analyzer.
mod pc_cursor_guard;
use pc_cursor_guard::SelfDrawnCursorGuard;
use ruler_core::{Analyzer, BattleState, PixelFormat,
    analysis::scanner, capture::{CapturedFrame, CaptureBackend, WgcController}};
use std::{cell::RefCell, ffi::{CStr,c_char}, panic::{catch_unwind,AssertUnwindSafe},time::Instant};
use serde_json::{Value,json};

struct Reader {
    source: Option<WgcController>,
    guard: SelfDrawnCursorGuard,
    analyzer: Analyzer,
    size: (u32,u32),
    last: i32,
    cycle: i32,
    id: u64,
    origin: Instant,
}

impl Reader {
    fn analyze(&mut self, frame: CapturedFrame) -> Result<Value,String> {
        let captured=self.origin.elapsed().as_nanos() as u64;
        let (w,h)=(frame.width,frame.height);
        if (w,h)!=self.size {
            if self.size!=(0,0) {return Err("window resized".into());}
            self.size=(w,h);
            self.analyzer.set_roi(w as i32,h as i32);
        }
        self.id+=1;
        let mut state=scanner::detect_battle_state_with_ui_scaler(
            &frame.data,w,h,frame.format,self.analyzer.ui_scaler());
        let window=self.source.as_ref().and_then(|s|s.window_info());
        let blocked=self.guard.should_pause_for_frame(window,self.analyzer.roi(),state);
        let mut logical=None;
        if !blocked {
            let result=self.analyzer.analyze_captured_frame(&frame)?;
            state=result.battle_state;
            logical=result.logical_frame;
            if state==BattleState::BattleBegin || logical.is_some(){self.last=result.elapsed_frames;}
            self.cycle=result.total_frames_in_cycle;
        }
        Ok(json!({"frameId":self.id,"captureTimestampNs":captured,"battleState":state.as_str(),
            "cursorBlocked":blocked,"isRunning":logical.is_some(),"currentFrame":logical,
            "totalElapsedFrames":self.last,"totalFramesInCycle":self.cycle,"width":w,"height":h}))
    }
}
thread_local! { static READER: RefCell<Option<Reader>> = const { RefCell::new(None) }; }

// Caller owns the output buffer. Return -1 on error, 0 for a skipped sample.
fn respond(out:*mut u8, len:usize, f:impl FnOnce()->Result<Value,String>)->i32{
    if out.is_null() || len<2{return -1;}
    let res=catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|_|Err("reader panic".into()));
    let (s,code)=match res {
        Ok(Value::Null)=>(String::new(),0),
        Ok(v)=>(v.to_string(),1),
        Err(e)=>(e,-1),
    };
    let n=s.len().min(len-1);
    unsafe {std::ptr::copy_nonoverlapping(s.as_ptr(),out,n); *out.add(n)=0;}
    if n<s.len(){-1}else{code}
}

#[no_mangle]
pub unsafe extern "C" fn f07_open(hwnd:isize,cal:*const c_char,ui:f64,cursor:f64,out:*mut u8,len:usize)->i32{
    respond(out,len,||{
        if cal.is_null(){return Err("missing calibration".into());}
        let mut analyzer=Analyzer::new();
        analyzer.set_ui_scaler(ui);
        analyzer.load_calibration_json(CStr::from_ptr(cal).to_str().map_err(|e|e.to_string())?)?;
        let source=if hwnd==0 {None} else {
            let mut s=WgcController::new(Some(hwnd),None,None);
            s.connect()?;
            if s.window_info().map(|w|w.hwnd)!=Some(hwnd){return Err("capture target mismatch".into());}
            Some(s)
        };
        READER.with(|r|*r.borrow_mut()=Some(Reader{source,guard:SelfDrawnCursorGuard::new(ui,cursor),
            analyzer,size:(0,0),last:0,cycle:0,id:0,origin:Instant::now()}));
        Ok(json!({"version":1}))
    })
}

#[no_mangle]
pub unsafe extern "C" fn f07_next(data:*const u8,bytes:usize,w:u32,h:u32,out:*mut u8,len:usize)->i32{
    respond(out,len,||READER.with(|r|{
        let mut slot=r.borrow_mut();
        let reader=slot.as_mut().ok_or("reader is closed")?;
        let frame=if let Some(s)=reader.source.as_mut(){
            match s.capture_frame(){
                Ok(frame)=>frame,
                Err(err) if err.contains("signalled but no frame") =>return Ok(Value::Null),
                Err(err)=>return Err(err),
            }
        }else{
            if data.is_null() || !(320..=8192).contains(&w) || !(180..=8192).contains(&h) ||
                bytes!=w as usize*h as usize*4 {return Err("invalid BGRA image".into());}
            CapturedFrame{data:std::slice::from_raw_parts(data,bytes).to_vec(),width:w,height:h,format:PixelFormat::Bgra}
        };
        reader.analyze(frame)
    }))
}
#[no_mangle]
pub extern "C" fn f07_close(){
    let _=catch_unwind(||READER.with(|r|{r.borrow_mut().take();}));
}
